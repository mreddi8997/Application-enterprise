#!/usr/bin/env bash
set -euo pipefail

work="$(mktemp -d /var/tmp/petclinic-bootstrap.XXXXXXXX)"
jar_temp=''
trap 'rm -rf -- "$work"; if [[ -n "$jar_temp" ]]; then rm -f -- "$jar_temp"; fi' EXIT

install_aws_cli() (
    cd "$work"
    architecture="$(uname -m)"
    case "$architecture" in
        x86_64|aarch64) ;;
        *) echo 'Unsupported architecture for AWS CLI' >&2; exit 1 ;;
    esac
    url="https://awscli.amazonaws.com/awscli-exe-linux-$architecture.zip"
    curl -fsSL --retry 2 --max-time 120 "$url" -o aws.zip
    curl -fsSL --retry 2 --max-time 30 "$url.sig" -o aws.zip.sig
    curl -fsSL --retry 2 --max-time 30 \
        https://docs.aws.amazon.com/cli/latest/userguide/getting-started-install.html -o aws-install.html
    python3 - <<'PY'
from html import unescape
from pathlib import Path
import re

match = re.search(
    r"-----BEGIN PGP PUBLIC KEY BLOCK-----.*?-----END PGP PUBLIC KEY BLOCK-----",
    unescape(Path("aws-install.html").read_text()), re.S,
)
if match is None:
    raise SystemExit("AWS CLI signing key was unavailable")
key = re.sub(r"<[^>]+>", "", match.group())
Path("aws.asc").write_text("\n".join(line.strip() for line in key.splitlines()) + "\n")
PY
    install -d -m 0700 gnupg
    gpg --homedir "$PWD/gnupg" --batch --import aws.asc
    fingerprint="$(gpg --homedir "$PWD/gnupg" --batch --with-colons --list-keys | awk -F: '$1=="fpr" {print $10; exit}')"
    [[ "$fingerprint" == FB5DB77FD5C118B80511ADA8A6310ACC4672475C ]]
    gpg --homedir "$PWD/gnupg" --batch --verify aws.zip.sig aws.zip
    python3 - <<'PY'
from pathlib import Path
from zipfile import ZipFile

with ZipFile("aws.zip") as archive:
    archive.extractall()
    for member in archive.infolist():
        mode = (member.external_attr >> 16) & 0o777
        if mode and not member.is_dir():
            Path(member.filename).chmod(mode)
PY
    ./aws/install --bin-dir /usr/local/bin --install-dir /usr/local/aws-cli
)

if ! command -v aws >/dev/null 2>&1; then
    install_aws_cli
fi
export AWS_PAGER=''

release_settings="$(python3 - <<'PY'
import json
from pathlib import Path

config = json.loads(Path("/etc/petclinic/release.json").read_text())
print("\n".join(config.get(field) or "" for field in
                ("region", "bucket", "prefix", "artifact_key", "artifact_sha256")))
PY
)"
readarray -t release_config <<< "$release_settings"
release_key="${release_config[3]:-}"
artifact_sha="${release_config[4]:-}"

if [[ -n "$release_key" || -n "$artifact_sha" ]]; then
    region="${release_config[0]:?}"
    bucket="${release_config[1]:?}"
    prefix="${release_config[2]:?}"
    [[ "$release_key" == "${prefix%/}/releases/"*"/app.jar" && "$artifact_sha" =~ ^[0-9a-f]{64}$ ]]
    jar_temp="$(mktemp /opt/petclinic/.release-XXXXXXXX)"
    aws --region "$region" s3api get-object --bucket "$bucket" --key "$release_key" "$jar_temp" >/dev/null
    printf '%s  %s\n' "$artifact_sha" "$jar_temp" | sha256sum --check --status
    chmod 0644 "$jar_temp"
    mv -f -- "$jar_temp" /opt/petclinic/app.jar
    jar_temp=''
    install -d -m 0755 /var/lib/petclinic/releases
    touch "/var/lib/petclinic/releases/$artifact_sha"
fi

systemctl daemon-reload
systemctl restart petclinic.service
