# syntax=docker/dockerfile:1
FROM pragent/pr-agent:0.50.0@sha256:8978ae8f025883159ccc6f5bec51e6553347c77d14dbc5ca4bf3bb4a8726eb43
ARG TARGETARCH
RUN python - "$TARGETARCH" <<'PYTHON'
import hashlib
import io
from pathlib import Path
import shutil
import sys
import tarfile
import urllib.request

arch, checksum = {
    "amd64": ("x64-baseline", "17c200fd4b2289954cc01552559f9b6d03ec157b2ddfb5eb54144f491656333d"),
    "arm64": ("arm64", "fae5be262d693b7c5e562856cc473e59e741772936db0c0600ac0d5ed5bd088b"),
}[sys.argv[1]]
url = f"https://github.com/anomalyco/opencode/releases/download/v1.19.5/opencode-linux-{arch}.tar.gz"
with urllib.request.urlopen(url, timeout=180) as response:
    data = response.read()
if hashlib.sha256(data).hexdigest() != checksum:
    sys.exit("OpenCode archive checksum mismatch")
binary = Path("/usr/local/bin/opencode")
with tarfile.open(fileobj=io.BytesIO(data), mode="r:gz") as archive:
    with archive.extractfile("opencode") as source, binary.open("wb") as target:
        shutil.copyfileobj(source, target)
binary.chmod(0o755)
PYTHON
RUN /usr/local/bin/opencode --version
WORKDIR /bot
COPY src/ ./src/
COPY prompts/ ./prompts/
COPY locales/ ./locales/
ENTRYPOINT []
CMD ["python", "-u", "src/bot.py"]
