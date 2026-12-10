# SPDX-License-Identifier: MIT
"""Execute the C2 target archive receiver in a disposable, networkless container."""
import argparse
import base64
from pathlib import Path
import subprocess
import sys

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from scripts.operations.protection.control_plane_restore_transport import _REMOTE_RECEIVER


def parser():
    value = argparse.ArgumentParser(description=__doc__)
    value.add_argument("--image", default="python:3.12-slim")
    return value


def main(argv=None, *, runner=subprocess.run):
    args = parser().parse_args(argv)
    image = args.image
    if not isinstance(image, str) or not image or any(ord(char) < 32 for char in image):
        raise SystemExit("invalid container image")
    checked = runner(["docker", "image", "inspect", image], check=False,
                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    if checked.returncode:
        raise SystemExit("container image must already be available locally")

    payload = b"atlas-c2-verified-archive-smoke"
    encoded = base64.b64encode(_REMOTE_RECEIVER.encode("utf-8")).decode("ascii")
    script = f'''import base64, hashlib, io, os, stat, sys
receiver=base64.b64decode({encoded!r})
base='/var/lib/atlas-kubekit/control-plane-restore/c2-receiver-smoke'
payload={payload!r}
class Input:
    def __init__(self, data): self.buffer=io.BytesIO(data)
def invoke(expected_hash, data):
    sys.argv=['receiver',base,str(len(data)),expected_hash]
    sys.stdin=Input(data)
    exec(compile(receiver,'<c2-receiver>','exec'),{{}})
try:
    invoke('{'0'*64}',payload)
except SystemExit as error:
    if error.code != 6: raise
else:
    raise AssertionError('receiver accepted an invalid digest')
assert not os.path.lexists(base), 'failed receiver left target directories behind'
invoke(hashlib.sha256(payload).hexdigest(),payload)
path=base+'/incoming/payload.tar'
assert open(path,'rb').read()==payload
details=os.stat(path)
assert stat.S_IMODE(details.st_mode)==0o600 and details.st_uid==0
print('bad-digest-rejected-cleanly; same-target-retry-staged')
'''
    result = runner(
        ["docker", "run", "--rm", "-i", "--network", "none", image,
         "python3", "-c", script],
        input=payload, check=False, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
    )
    if result.returncode:
        diagnostic = result.stderr.decode("utf-8", "replace")[-1000:]
        raise SystemExit("C2 receiver smoke failed: " + diagnostic)
    expected = b"bad-digest-rejected-cleanly; same-target-retry-staged\n"
    if result.stdout != expected:
        raise SystemExit("C2 receiver smoke returned unexpected evidence")
    print(result.stdout.decode("ascii"), end="")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
