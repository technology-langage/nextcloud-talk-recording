# SPDX-FileCopyrightText: 2026 technology-langage
# SPDX-License-Identifier: AGPL-3.0-or-later

# 録画サーバーのイメージ（研究会用、2026-12-23）
# 本家の docker-compose/Dockerfile は Ubuntu 20.04 で Firefox が新しくならないので、Debian 13 で作る。
# 本家のファイルには触らない（毎日の Sync Fork がぶつからないように、このフォルダに分けてある）。
# - Firefox は Debian の firefox-esr（長期サポート版）。作り直すたびに、その時点の新しい版が入る
# - geckodriver は Debian にないので、入った Firefox に合う版を Selenium に選ばせて入れる
# - Chromium は録画に使っていないので入れない
# - procps（ps）は NAS の見張り recorder-check.sh が使う
FROM debian:13-slim

ENV DEBIAN_FRONTEND=noninteractive

RUN apt-get update \
 && apt-get -y upgrade \
 && apt-get -y install --no-install-recommends \
      ca-certificates tzdata procps openssl \
      python3 python3-venv \
      ffmpeg pulseaudio pulseaudio-utils xvfb xauth \
      firefox-esr firefox-esr-l10n-ja \
      fonts-dejavu-core fonts-noto-color-emoji \
 && rm -rf /var/lib/apt/lists/* \
 && { [ -e /usr/bin/firefox ] || ln -s /usr/bin/firefox-esr /usr/bin/firefox; }

RUN useradd --create-home --uid 1000 recording
COPY server.conf.in /etc/nextcloud-talk-recording/server.conf
RUN sed --in-place 's/#listen =.*/listen = 0.0.0.0:8000/' /etc/nextcloud-talk-recording/server.conf

# 音の受け皿を 48000Hz に（44100Hz だと約35秒おきに音が途切れた）
COPY langage/pulse-daemon.conf /etc/pulse/daemon.conf

# Debian 13 の Python はシステムへの pip を断るので、専用の置き場所（venv）に入れる
RUN python3 -m venv /opt/recording
ENV PATH=/opt/recording/bin:$PATH
COPY src /tmp/recording/
COPY pyproject.toml /tmp/recording/
RUN pip install --no-cache-dir /tmp/recording/ && rm -rf /tmp/recording

COPY langage/get-geckodriver.py /tmp/get-geckodriver.py
RUN python3 /tmp/get-geckodriver.py && rm -rf /tmp/get-geckodriver.py /root/.cache && geckodriver --version

# 動作の試験（GitHub で配る前と、PC で入れ替える前に動かす）
COPY langage/smoke.py langage/smoke.html /opt/recording/smoke/

WORKDIR /home/recording/
USER recording
CMD ["python3", "-m", "nextcloud.talk.recording", "--config", "/etc/nextcloud-talk-recording/server.conf"]
