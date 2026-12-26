# Connect to the server

## Install the client

Download [the project's osu!lazer fork](https://github.com/ShindouAris/osu/releases) for your device. The official osu!lazer client needs an endpoint patch to connect to this server.

## Configure the connection

1. Open osu!lazer and sign out of your current account.
2. Go to **Settings → Debug → Server** and turn on **Use custom server**.
3. Set **Server URL** to `{{SERVER_URL}}`. If the deployment uses one hostname for all services, use the same address for **Spectator socket URL**, **Multiplayer socket URL**, and **Metadata socket URL**. If the operator provided separate addresses, use those instead.
4. Set **Client ID** to `{{CLIENT_ID}}`. If your build requires a **Client secret**, use the connection code provided by the server operator.
5. Select **Restart to apply**. Once the client reopens, sign in with your account on this server or register in the client.

## Troubleshooting

- If you can sign in but cannot join rooms or spectate, check all three socket URLs and restart the client.
- If authentication fails, compare **Server URL**, **Client ID**, and **Client secret** with the values provided by the server operator.
