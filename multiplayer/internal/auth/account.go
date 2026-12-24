package auth

import (
	"context"
	"fmt"
	"net/http"
	"strings"
	"time"
)

// AccountCheck consults the authoritative account state after a JWT has been authenticated.
func AccountCheck(apiURL, key string, client *http.Client) func(context.Context, int32) (bool, error) {
	if apiURL == "" {
		return nil
	}
	if client == nil {
		client = http.DefaultClient
	}
	return func(ctx context.Context, userID int32) (bool, error) {
		ctx, cancel := context.WithTimeout(ctx, 3*time.Second)
		defer cancel()
		url := fmt.Sprintf("%s/internal/multiplayer/users/%d/access", strings.TrimRight(apiURL, "/"), userID)
		req, err := http.NewRequestWithContext(ctx, http.MethodGet, url, nil)
		if err != nil {
			return false, err
		}
		req.Header.Set("X-Internal-Key", key)
		response, err := client.Do(req)
		if err != nil {
			return false, err
		}
		defer response.Body.Close()
		switch response.StatusCode {
		case http.StatusNoContent:
			return true, nil
		case http.StatusForbidden:
			return false, nil
		default:
			return false, fmt.Errorf("account check returned HTTP %d", response.StatusCode)
		}
	}
}
