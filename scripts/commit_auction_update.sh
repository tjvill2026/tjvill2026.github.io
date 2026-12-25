#!/bin/sh
set -e
git config user.name "github-actions[bot]"
git config user.email "41898282+github-actions[bot]@users.noreply.github.com"
git add auction-map/data/yangcheon.json auction-map/data/gangseo.json auction-map/data/bucheon.json auction-map/data/eunpyeong.json auction-map/data/seodaemun.json auction-map/data/mapo.json auction-map/data/yeongdeungpo.json auction-map/data/guro.json auction-map/data/geumcheon.json auction-map/data/dongjak.json auction-map/data/gwanak.json auction-map/data/seocho.json auction-map/data/gangnam.json auction-map/data/songpa.json auction-map/data/gangdong.json auction-map/data/dobong.json auction-map/data/gangbuk.json auction-map/data/seongbuk.json auction-map/data/manifest.json
if git diff --cached --quiet; then
  echo "no changes"
  exit 0
fi
TODAY=$(TZ=Asia/Seoul date +%F)
git commit -m "chore(auction-map): daily auto update $TODAY"
git pull --rebase origin main
git push origin HEAD:main
