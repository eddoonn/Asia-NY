"""Demo FX order journal. One compare-and-swap per irreversible step."""

import base64
import json
import os
from pathlib import Path

import requests

BRANCH = "fx-demo-state"
FILE = "fx-orders.enc"
REPO = "eddoonn/Asia-NY"


class Local:
    def __init__(self, path):
        self.path = Path(path)
        self.data = (
            json.loads(self.path.read_text(encoding="utf8"))
            if self.path.exists()
            else {"orders": []}
        )
        if not isinstance(self.data["orders"], list):
            raise ValueError("Invalid local FX records")

    def save(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.data, indent=2), encoding="utf8")
        tmp.replace(self.path)


class Hosted:
    def __init__(self):
        from cryptography.fernet import Fernet

        if (
            os.environ["GITHUB_REPOSITORY"] != REPO
            or os.environ["GITHUB_REF"] != "refs/heads/master"
        ):
            raise ValueError("Unexpected FX branch")
        self.box = Fernet(os.environ["FX_STATE_KEY"].encode())
        self.url = f"https://api.github.com/repos/{REPO}/contents/{FILE}"
        self.headers = {"Authorization": "Bearer " + os.environ["GH_TOKEN"]}
        self.sha, self.data = self.read()

    def read(self):
        r = requests.get(
            self.url,
            headers=self.headers,
            params={"ref": BRANCH},
            timeout=12,
            allow_redirects=False,
        )
        if r.status_code != 200:
            raise RuntimeError("FX journal unavailable")
        item = r.json()
        data = json.loads(self.box.decrypt(base64.b64decode(item["content"])))
        if data["version"] != 1 or not isinstance(data["orders"], list):
            raise ValueError("Invalid FX journal")
        return item["sha"], data

    def save(self):
        token = self.box.encrypt(json.dumps(self.data, allow_nan=False).encode())
        payload = {
            "message": "Checkpoint demo FX monitor",
            "branch": BRANCH,
            "sha": self.sha,
            "content": base64.b64encode(token).decode(),
        }
        r = requests.put(
            self.url,
            headers=self.headers,
            json=payload,
            timeout=15,
            allow_redirects=False,
        )
        if r.status_code != 200:
            raise RuntimeError("FX checkpoint failed or changed concurrently")
        self.sha = r.json()["content"]["sha"]

    def verify(self):
        self.save()
        sha, copy = self.read()
        if (sha, copy) != (self.sha, self.data):
            raise ValueError("FX journal read-back mismatch")
