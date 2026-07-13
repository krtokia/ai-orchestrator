#!/usr/bin/env bash
# 공급자 하나에 대해 S1~S6를 순차 실행
set -u
cd "$(dirname "$0")"
provider="$1"
echo "[$(date -Is)] S1 $provider"; bash s1.sh "$provider"
echo "[$(date -Is)] S2 $provider (10 runs)"; bash s2.sh "$provider" 10
echo "[$(date -Is)] S3 $provider"; bash s3.sh "$provider"
echo "[$(date -Is)] S4 $provider"; bash s4.sh "$provider"
echo "[$(date -Is)] S5 $provider"; bash s5.sh "$provider"
echo "[$(date -Is)] S6 $provider"; bash s6.sh "$provider"
echo "[$(date -Is)] ALL DONE $provider"
