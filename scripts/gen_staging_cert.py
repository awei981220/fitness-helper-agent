"""生成 staging 自签 TLS 证书（R-35-03）。

仅用于本机 Docker staging 与生产同构验证（TLS/HSTS/Secure Cookie 行为）；
生产环境使用真实 CA 证书或由托管负载均衡终止 TLS。

用法（项目根目录）：  python scripts/gen_staging_cert.py
产物：deploy/staging/certs/staging.crt + staging.key（已 git 忽略）
"""

from __future__ import annotations

import subprocess
from pathlib import Path

CERT_DIR = Path(__file__).resolve().parent.parent / "deploy" / "staging" / "certs"


def main() -> int:
    CERT_DIR.mkdir(parents=True, exist_ok=True)
    crt, key = CERT_DIR / "staging.crt", CERT_DIR / "staging.key"
    if crt.exists() and key.exists():
        print(f"证书已存在：{crt}")
        return 0
    subprocess.run(
        ["openssl", "req", "-x509", "-newkey", "rsa:2048",
         "-keyout", str(key), "-out", str(crt),
         "-days", "825", "-nodes",
         "-subj", "/CN=localhost",
         "-addext", "subjectAltName=DNS:localhost,IP:127.0.0.1"],
        check=True, capture_output=True)
    print(f"已生成自签证书：{crt}\n  （CN=localhost，825 天；仅 staging 使用）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
