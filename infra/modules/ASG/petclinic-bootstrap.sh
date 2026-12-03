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

metadata='http://169.254.169.254/latest'
token="$(curl --noproxy '*' -fsS --retry 3 --max-time 5 -X PUT \
    -H 'X-aws-ec2-metadata-token-ttl-seconds: 300' "$metadata/api/token")"

metadata_get() {
    curl --noproxy '*' -fsS --retry 3 --max-time 5 \
        -H "X-aws-ec2-metadata-token: $token" "$metadata/meta-data/$1"
}

status="$(curl --noproxy '*' -sS --max-time 5 -o "$work/group" -w '%{http_code}' \
    -H "X-aws-ec2-metadata-token: $token" "$metadata/meta-data/tags/instance/PetclinicReleaseGroup")"
case "$status" in
    404) release_group='' ;;
    200) release_group="$(cat "$work/group")" ;;
    *) echo "Could not read EC2 release metadata: HTTP $status" >&2; exit 1 ;;
esac

if [[ -n "$release_group" ]]; then
    [[ "$release_group" =~ ^petclinic-rel-[0-9a-f]{12}$ ]]
    release_key="$(metadata_get tags/instance/PetclinicReleaseKey)"
    artifact_sha="$(metadata_get tags/instance/PetclinicReleaseSha256)"
    instance_id="$(metadata_get instance-id)"
    readarray -t release_config < <(python3 - <<'PY'
import json
from pathlib import Path
config = json.loads(Path("/etc/petclinic/release.json").read_text())
for field in ("region", "bucket", "prefix"):
    if not config[field]:
        raise SystemExit(f"Missing Petclinic release configuration: {field}")
    print(config[field])
PY
    )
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
fi

systemctl daemon-reload
systemctl restart petclinic.service

if [[ -n "$release_group" ]]; then
    for ((attempt = 1; attempt <= 60; attempt++)); do
        code="$(curl -sS -o /dev/null -w '%{http_code}' --max-time 4 http://127.0.0.1:8080/vets.html || true)"
        if [[ "$code" == 200 ]]; then
            aws --region "$region" autoscaling complete-lifecycle-action \
                --lifecycle-hook-name petclinic-release-ready \
                --auto-scaling-group-name "$release_group" \
                --lifecycle-action-result CONTINUE --instance-id "$instance_id"
            exit 0
        fi
        sleep 4
    done
    echo 'The new Petclinic release failed the local database-backed probe' >&2
    exit 1
fi
