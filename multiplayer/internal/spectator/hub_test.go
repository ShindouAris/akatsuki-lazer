package spectator

import (
	"context"
	"crypto/rand"
	"crypto/rsa"
	"crypto/x509"
	"encoding/pem"
	"net/http"
	"net/http/httptest"
	"strconv"
	"strings"
	"sync"
	"testing"
	"time"

	"github.com/coder/websocket"
	"github.com/golang-jwt/jwt/v5"
	"github.com/vmihailenco/msgpack/v5"

	"akatsuki/multiplayer/internal/auth"
	"akatsuki/multiplayer/internal/signalr"
)

type fakeBackend struct{ reject bool }

func (f fakeBackend) ValidatePlay(context.Context, int32, int64, *int32, *int32) (bool, string, error) {
	return !f.reject, "rejected", nil
}
func (fakeBackend) Username(_ context.Context, id int32) (string, error) {
	return "user" + strconv.Itoa(int(id)), nil
}

type fakeFrames struct {
	mu      sync.Mutex
	bundles [][]byte
	closed  bool
}

func (f *fakeFrames) Open(int64) FrameSink { return f }
func (f *fakeFrames) Append(b []byte) {
	f.mu.Lock()
	f.bundles = append(f.bundles, b)
	f.mu.Unlock()
}
func (f *fakeFrames) Close(context.Context) error {
	f.mu.Lock()
	f.closed = true
	f.mu.Unlock()
	return nil
}

type env struct {
	ts     *httptest.Server
	hub    *Hub
	key    *rsa.PrivateKey
	frames *fakeFrames
}

func newEnv(t *testing.T, backend Backend) *env {
	t.Helper()
	key, err := rsa.GenerateKey(rand.Reader, 2048)
	if err != nil {
		t.Fatal(err)
	}
	der, _ := x509.MarshalPKIXPublicKey(&key.PublicKey)
	verifier, err := auth.NewVerifier(pem.EncodeToMemory(&pem.Block{Type: "PUBLIC KEY", Bytes: der}), "5")
	if err != nil {
		t.Fatal(err)
	}
	frames := &fakeFrames{}
	h := New(verifier, Options{Backend: backend, Frames: frames, ScoreProcessedRetry: 10 * time.Millisecond})
	server := &signalr.Server{Handler: h}
	mux := http.NewServeMux()
	mux.HandleFunc("GET /spectator", server.ServeWS)
	ts := httptest.NewServer(mux)
	t.Cleanup(ts.Close)
	return &env{ts: ts, hub: h, key: key, frames: frames}
}

type client struct {
	t  *testing.T
	ws *websocket.Conn
}

func (e *env) connect(t *testing.T, id int) *client {
	t.Helper()
	tok, err := jwt.NewWithClaims(jwt.SigningMethodRS256, jwt.MapClaims{
		"sub": strconv.Itoa(id), "type": "access", "aud": "5", "exp": time.Now().Add(time.Hour).Unix(),
	}).SignedString(e.key)
	if err != nil {
		t.Fatal(err)
	}
	ctx, cancel := context.WithTimeout(context.Background(), 5*time.Second)
	defer cancel()
	ws, _, err := websocket.Dial(ctx, "ws"+strings.TrimPrefix(e.ts.URL, "http")+"/spectator",
		&websocket.DialOptions{HTTPHeader: http.Header{"Authorization": {"Bearer " + tok}}})
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { ws.CloseNow() })
	_ = ws.Write(ctx, websocket.MessageText, []byte(`{"protocol":"messagepack","version":1}`+"\x1e"))
	if _, _, err := ws.Read(ctx); err != nil {
		t.Fatal(err)
	}
	return &client{t: t, ws: ws}
}

func (c *client) send(method string, args ...any) {
	body, err := msgpack.Marshal([]any{1, map[string]any{}, nil, method, args})
	if err != nil {
		c.t.Fatal(err)
	}
	framed := append(signalrLength(len(body)), body...)
	ctx, cancel := context.WithTimeout(context.Background(), 5*time.Second)
	defer cancel()
	if err := c.ws.Write(ctx, websocket.MessageBinary, framed); err != nil {
		c.t.Fatal(err)
	}
}

func signalrLength(n int) []byte {
	var out []byte
	for {
		b := byte(n & 0x7f)
		n >>= 7
		if n > 0 {
			out = append(out, b|0x80)
			continue
		}
		return append(out, b)
	}
}

// next returns the next callback target and its arguments, skipping pings.
func (c *client) next() (string, []msgpack.RawMessage) {
	c.t.Helper()
	ctx, cancel := context.WithTimeout(context.Background(), 3*time.Second)
	defer cancel()
	for {
		_, data, err := c.ws.Read(ctx)
		if err != nil {
			c.t.Fatalf("waiting for a callback: %v", err)
		}
		messages, err := signalr.Decode(data)
		if err != nil {
			c.t.Fatal(err)
		}
		for _, m := range messages {
			if m.Type == signalr.TypeInvocation {
				return m.Target, m.Args
			}
		}
	}
}

func (c *client) expect(target string) []msgpack.RawMessage {
	c.t.Helper()
	got, args := c.next()
	if got != target {
		c.t.Fatalf("got callback %q, want %q", got, target)
	}
	return args
}

func state(beatmap, ruleset, st int) []any {
	return []any{beatmap, ruleset, []any{}, st, map[int]int{}}
}

func bundle() []any {
	return []any{[]any{1, 1.0, 1, 1, map[int]int{}, nil, nil, []any{}}, []any{}}
}

func TestStreamReachesWatcher(t *testing.T) {
	e := newEnv(t, fakeBackend{})
	player, watcher := e.connect(t, 1), e.connect(t, 2)

	watcher.send("StartWatchingUser", 1)
	player.expect("UserStartedWatching")

	player.send("BeginPlaySessionV2", 99, state(10, 0, 1))
	watcher.expect("UserBeganPlaying")

	player.send("SendFrameDataV2", 99, bundle())
	args := watcher.expect("UserSentFrames")
	var parts []msgpack.RawMessage
	if err := msgpack.Unmarshal(args[1], &parts); err != nil {
		t.Fatal(err)
	}
	var header []msgpack.RawMessage
	if err := msgpack.Unmarshal(parts[0], &header); err != nil || len(header) != 8 {
		t.Fatalf("header %d entries, err=%v", len(header), err)
	}
	if len(header[6]) == 0 || header[6][0] == 0xc0 {
		t.Fatal("received time was not stamped")
	}

	player.send("EndPlaySessionV2", 99, 3)
	watcher.expect("UserFinishedPlaying")

	e.frames.mu.Lock()
	defer e.frames.mu.Unlock()
	if len(e.frames.bundles) != 1 || !e.frames.closed {
		t.Fatalf("replay: %d bundles, closed=%v", len(e.frames.bundles), e.frames.closed)
	}
}

func TestRejectedPlayIsNotBroadcast(t *testing.T) {
	e := newEnv(t, fakeBackend{reject: true})
	player, watcher := e.connect(t, 1), e.connect(t, 2)
	watcher.send("StartWatchingUser", 1)
	player.expect("UserStartedWatching")

	player.send("BeginPlaySessionV2", 99, state(10, 0, 1))
	player.send("SendFrameDataV2", 99, bundle())
	time.Sleep(200 * time.Millisecond)

	e.hub.mu.RLock()
	defer e.hub.mu.RUnlock()
	for c := range e.hub.conns {
		if c.UserID == 1 && e.hub.conns[c].play != nil {
			t.Fatal("a rejected play started")
		}
	}
}

func TestConfiguredModsDoNotConsumeReplayFrames(t *testing.T) {
	e := newEnv(t, fakeBackend{})
	player := e.connect(t, 1)
	// Two mods. DA's settings array declares one pair but writes a key and a value.
	mods := append(msgpack.RawMessage{0x92, 0x92, 0xa2, 'D', 'A', 0x91, 0xab}, "circle_size"...)
	mods = append(mods, 0x04, 0x92, 0xa2, 'R', 'X', 0x90)
	player.send("BeginPlaySessionV2", 99, []any{10, 0, mods, 1, map[int]int{}})
	player.send("SendFrameDataV2", 99, []any{
		[]any{1, 1.0, 1, 1, map[int]int{}, nil, nil, mods, 123, []int{}},
		[][]int{{125, 10, 20, 1}},
	})
	player.send("EndPlaySessionV2", 99, 3)

	deadline := time.Now().Add(time.Second)
	for time.Now().Before(deadline) {
		e.frames.mu.Lock()
		closed := e.frames.closed
		bundles := append([][]byte(nil), e.frames.bundles...)
		e.frames.mu.Unlock()
		if closed {
			if len(bundles) != 1 {
				t.Fatalf("got %d stored bundles, want 1", len(bundles))
			}
			var parts []msgpack.RawMessage
			if err := msgpack.Unmarshal(bundles[0], &parts); err != nil {
				t.Fatal(err)
			}
			var frames [][]int
			if len(parts) != 2 {
				t.Fatalf("got %d bundle fields, want 2", len(parts))
			}
			if err := msgpack.Unmarshal(parts[1], &frames); err != nil {
				t.Fatal(err)
			}
			if len(frames) != 1 || len(frames[0]) != 4 || frames[0][0] != 125 {
				t.Fatalf("lost input frames: %v", frames)
			}
			return
		}
		time.Sleep(10 * time.Millisecond)
	}
	t.Fatal("play did not finish")
}

func TestLateWatcherAndDisconnect(t *testing.T) {
	e := newEnv(t, fakeBackend{})
	player := e.connect(t, 1)
	player.send("BeginPlaySessionV2", 99, state(10, 0, 1))
	time.Sleep(100 * time.Millisecond)

	watcher := e.connect(t, 2)
	watcher.send("StartWatchingUser", 1)
	watcher.expect("UserBeganPlaying")

	player.ws.CloseNow()
	watcher.expect("UserFinishedPlaying")
}

func TestWatcherJoiningDuringPauseReceivesSnapshotAndResumedFrames(t *testing.T) {
	e := newEnv(t, fakeBackend{})
	player, first := e.connect(t, 1), e.connect(t, 2)
	first.send("StartWatchingUser", 1)
	player.expect("UserStartedWatching")
	player.send("BeginPlaySessionV2", 99, state(10, 0, 1))
	first.expect("UserBeganPlaying")

	sendFrame := func(timestamp int) {
		data := bundle()
		data[1] = [][]int{{timestamp, 10, 20, 1}}
		player.send("SendFrameDataV2", 99, data)
	}
	sendFrame(100)
	beforePause := first.expect("UserSentFrames")[1]

	late := e.connect(t, 3)
	late.send("StartWatchingUser", 1)
	snapshot := late.expect("UserBeganPlaying")[1]
	beatmapID, rulesetID, err := stateFields(snapshot)
	if err != nil || beatmapID == nil || *beatmapID != 10 || rulesetID == nil || *rulesetID != 0 {
		t.Fatalf("invalid play snapshot: beatmap=%v ruleset=%v error=%v", beatmapID, rulesetID, err)
	}
	if cached := late.expect("UserSentFrames")[1]; string(cached) != string(beforePause) {
		t.Fatal("late watcher did not receive the frame that preceded the pause")
	}

	sendFrame(200)
	afterResume := first.expect("UserSentFrames")[1]
	if resumed := late.expect("UserSentFrames")[1]; string(resumed) != string(afterResume) {
		t.Fatal("late watcher did not receive frames after resume")
	}
}

func TestScoreProcessedIsRetriedUntilDelivered(t *testing.T) {
	e := newEnv(t, fakeBackend{})
	e.hub.NotifyScoreProcessed(1, 5)
	time.Sleep(50 * time.Millisecond)
	player := e.connect(t, 1)
	player.expect("UserScoreProcessed")
}
