# SPDX-FileCopyrightText: 2026 technology-langage
# SPDX-License-Identifier: AGPL-3.0-or-later
"""
録画サーバーのイメージの動作の試験（Talk にはつながない。約35秒）。
録画と同じ部品で、試験用のページを15秒録画して中身を確かめる。
だめな所があれば NG を並べて終了コード 1。
使い方： docker run --rm イメージ python3 /opt/recording/smoke/smoke.py
"""
import functools
import http.server
import json
import logging
import os
import re
import subprocess
import sys
import threading
import time

import pulsectl
from pyvirtualdisplay import Display

import nextcloud.talk.recording.__main__  # pylint: disable=unused-import
from nextcloud.talk.recording import RECORDING_STATUS_AUDIO_AND_VIDEO
from nextcloud.talk.recording.Config import config
from nextcloud.talk.recording.Participant import SeleniumHelper
from nextcloud.talk.recording.RecorderArgumentsBuilder import RecorderArgumentsBuilder
from nextcloud.talk.recording.Service import newAudioSink

WIDTH, HEIGHT, SECONDS = 1280, 720, 15
bad = []


def check(name, ok, got):
    print(f"{'OK' if ok else 'NG'}  {name}: {got}", flush=True)
    if not ok:
        bad.append(name)


class Quiet(http.server.SimpleHTTPRequestHandler):
    def log_message(self, *args):  # pylint: disable=arguments-differ
        pass


def main():
    here = os.path.dirname(os.path.abspath(__file__))
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), functools.partial(Quiet, directory=here))
    threading.Thread(target=server.serve_forever, daemon=True).start()

    with open("/tmp/smoke.conf", "w", encoding="utf-8") as f:
        f.write("[backend]\nallowall = true\n")
    config.load("/tmp/smoke.conf")

    subprocess.run(["pulseaudio", "--start", "--exit-idle-time=120"], check=True)
    display = Display(size=(WIDTH, HEIGHT), manage_global_env=False)
    display.start()
    _, sink, source = newAudioSink("smoke")
    with pulsectl.Pulse("smoke") as pulse:
        rate = [s.sample_spec.rate for s in pulse.sink_list() if s.index == sink][0]
    check("音の受け皿が 48000Hz", rate == 48000, rate)

    env = display.env()
    env["PULSE_SINK"] = str(sink)
    helper = SeleniumHelper(logging.getLogger("smoke"), False)
    helper.startFirefox(WIDTH, HEIGHT, env, None, None, "")
    print("    Firefox", helper.driver.capabilities["browserVersion"], flush=True)
    helper.driver.get(f"http://localhost:{server.server_address[1]}/smoke.html")

    state = {}
    for _ in range(20):
        time.sleep(1)
        state = helper.driver.execute_script("return window.state()")
        if state["rtc"] == "connected" and state["time"] > 1:
            break
    check("WebRTC がつながり、映像が動く", state["rtc"] == "connected" and state["time"] > 1, state)
    size = helper.driver.execute_script("return [innerWidth, innerHeight]")
    check("画面いっぱいに表示（枠なし）", size == [WIDTH, HEIGHT], size)

    args = RecorderArgumentsBuilder().getRecorderArguments(
        RECORDING_STATUS_AUDIO_AND_VIDEO, display.new_display_var, str(source), WIDTH, HEIGHT, f"/tmp/smoke-{os.getpid()}")
    with open("/tmp/smoke.log", "w", encoding="utf-8") as log:
        recorder = subprocess.Popen(args, stdout=log, stderr=subprocess.STDOUT)  # pylint: disable=consider-using-with
        time.sleep(SECONDS)
        recorder.terminate()
        code = recorder.wait(30)
    check("録画の終わり方", code == 255, code)
    helper.driver.quit()
    helper.driver = None
    display.stop()

    probe = json.loads(subprocess.run(
        ["ffprobe", "-v", "error", "-show_entries", "stream=codec_type,width,height:format=duration", "-of", "json", args[-1]],
        capture_output=True, text=True, check=True).stdout)
    kinds = sorted(s["codec_type"] for s in probe["streams"])
    check("映像と音の両方がある", kinds == ["audio", "video"], kinds)
    length = float(probe["format"]["duration"])
    check("録画の長さ", SECONDS - 5 < length < SECONDS + 5, length)

    out = subprocess.run(
        ["ffmpeg", "-hide_banner", "-nostats", "-i", args[-1], "-af", "volumedetect", "-vf", "freezedetect=n=-60dB:d=3", "-f", "null", "-"],
        capture_output=True, text=True, check=True).stderr
    volume = re.search(r"mean_volume: (-?[\d.]+) dB", out)
    check("音が入っている", bool(volume) and float(volume.group(1)) > -35, volume and volume.group(1))
    check("映像が3秒以上固まっていない", "freeze_start" not in out, out.count("freeze_start"))


try:
    main()
except Exception as e:  # pylint: disable=broad-exception-caught
    check("試験が最後まで進む", False, repr(e))
print("結果:", "NG " + "、".join(bad) if bad else "OK", flush=True)
# ブラウザなどが残っていても必ず終わる
os._exit(1 if bad else 0)  # pylint: disable=protected-access
