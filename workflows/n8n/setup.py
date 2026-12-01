"""Create local ignored n8n state and a worker credential; never print the secret."""
import json
import os
from pathlib import Path
import secrets

root = Path(__file__).resolve().parents[2]
data = root / "data"
data.mkdir(exist_ok=True)
(data / "n8n").mkdir(exist_ok=True, mode=0o700)
token_file = data / "worker-token"
if not token_file.exists():
    with open(token_file, "x", opener=lambda path, flags: os.open(path, flags, 0o600)) as file:
        file.write(secrets.token_urlsafe(32))
token = token_file.read_text().strip()
if len(token) < 32:
    raise SystemExit("Existing worker token is too short; configure a valid token before continuing")
credential_file = data / "n8n-worker-credential.json"
credential_file.touch(mode=0o600, exist_ok=True)
credential_file.chmod(0o600)
credential_file.write_text(json.dumps([{
    "id": "flatscoutLocalWorker", "name": "FlatScout localhost worker", "type": "httpHeaderAuth",
    "data": {"name": "Authorization", "value": "Bearer " + token},
}]))
print("Created local n8n state and worker credential under ignored data/ (secret not displayed).")
