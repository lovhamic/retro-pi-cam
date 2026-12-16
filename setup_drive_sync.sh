#!/usr/bin/env bash
set -euo pipefail

FOLDER_ID="1T0xV5jHpW8pzXeoDquwO9mDbtW9-QG_t"
PI_HOST="${1:-pi5}"

echo "Opening Google Drive authorization in your browser..."
echo "Sign in with the Google account that can edit folder ${FOLDER_ID} and click Allow."
AUTH_OUT="$(rclone authorize "drive")"

TOKEN_JSON="$(printf '%s\n' "$AUTH_OUT" | grep -E '^\{.*"access_token".*\}$' | tail -n 1)"
if [ -z "$TOKEN_JSON" ]; then
  echo "Error: Could not extract OAuth token JSON from rclone authorize output."
  exit 1
fi

write_conf() {
  python3 - "$1" "$FOLDER_ID" <<'PY'
import configparser, os, sys
token, folder_id = sys.argv[1], sys.argv[2]
conf_dir = os.path.expanduser("~/.config/rclone")
os.makedirs(conf_dir, exist_ok=True)
conf_path = os.path.join(conf_dir, "rclone.conf")
cp = configparser.RawConfigParser()
if os.path.exists(conf_path):
    cp.read(conf_path)
cp["gdrive"] = {
    "type": "drive",
    "scope": "drive",
    "root_folder_id": folder_id,
    "token": token,
}
with open(conf_path, "w", encoding="utf-8") as fh:
    cp.write(fh)
os.chmod(conf_path, 0o600)
print(f"Configured gdrive in {conf_path}")
PY
}

write_conf "$TOKEN_JSON"

# Push exact rclone.conf to Pi 5 without shell-escaping JSON
ssh "$PI_HOST" "mkdir -p ~/.config/rclone"
scp "$HOME/.config/rclone/rclone.conf" "${PI_HOST}:~/.config/rclone/rclone.conf"
ssh "$PI_HOST" "chmod 600 ~/.config/rclone/rclone.conf"

echo "Verifying Drive access from ${PI_HOST}..."
ssh "$PI_HOST" "rclone lsf gdrive: --max-depth 1"
echo "Done! Background Drive sync on ${PI_HOST} will begin uploading automatically within 20 seconds."
