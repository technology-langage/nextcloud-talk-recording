#
# SPDX-FileCopyrightText: 2023 Nextcloud GmbH and Nextcloud contributors
# SPDX-License-Identifier: AGPL-3.0-or-later
#

"""
Module to join a call with a browser.
"""

import hashlib
import hmac
import json
import re
import threading
from datetime import datetime
from secrets import token_urlsafe
from shutil import disk_usage
from time import monotonic, sleep
from urllib.parse import urlparse

import websocket
from selenium.webdriver.chrome.options import Options as ChromeOptions
from selenium.webdriver.chrome.service import Service as ChromeService
from selenium.webdriver.chrome.webdriver import WebDriver as ChromeDriver
from selenium.webdriver.firefox.options import Options as FirefoxOptions
from selenium.webdriver.firefox.service import Service as FirefoxService
from selenium.webdriver.firefox.webdriver import WebDriver as FirefoxDriver

from .Config import config

class BiDiLogsHelper:
    """
    Helper class to get browser logs using the BiDi protocol.

    A new thread is started by each object to receive the logs, so they can be
    printed in real time even if the main thread is waiting for some script to
    finish.
    """

    def __init__(self, driver, parentLogger):
        if not 'webSocketUrl' in driver.capabilities:
            raise Exception('webSocketUrl not found in capabilities')

        self._logger = parentLogger.getChild('BiDiLogsHelper')

        self.realtimeLogsEnabled = False
        self.pendingLogs = []
        self.logsLock = threading.Lock()

        # Web socket connection is rejected by Firefox with "Bad request" if
        # "Origin" header is present; logs show:
        # "The handshake request has incorrect Origin header".
        self.websocket = websocket.create_connection(driver.capabilities['webSocketUrl'], suppress_origin=True)

        self.websocket.send(json.dumps({
            'id': 1,
            'method': 'session.subscribe',
            'params': {
                'events': ['log.entryAdded'],
            },
        }))

        self.initialLogsLock = threading.Lock()
        # pylint: disable=consider-using-with
        self.initialLogsLock.acquire()

        self.loggingThread = threading.Thread(target=self._processLogEvents, daemon=True)
        self.loggingThread.start()

        # Do not return until the existing logs were fetched, except if it is
        # taking too long.
        # pylint: disable=consider-using-with
        self.initialLogsLock.acquire(timeout=10)

    def __del__(self):
        if self.websocket:
            self.websocket.close()

        if self.loggingThread:
            self.loggingThread.join()

    def _messageFromEvent(self, event):
        if not 'params' in event:
            return '???'

        method = ''
        if 'method' in event['params']:
            method = event['params']['method']
        elif 'level' in event['params']:
            method = event['params']['level'] if event['params']['level'] != 'warning' else 'warn'

        text = ''
        if 'text' in event['params']:
            text = event['params']['text']

        time = '??:??:??'
        if 'timestamp' in event['params']:
            timestamp = event['params']['timestamp']

            # JavaScript timestamps are millisecond based, Python timestamps
            # are second based.
            time = datetime.fromtimestamp(timestamp / 1000).strftime('%H:%M:%S')

        methodShort = '?'
        if method == 'error':
            methodShort = 'E'
        elif method == 'warn':
            methodShort = 'W'
        elif method == 'log':
            methodShort = 'L'
        elif method == 'info':
            methodShort = 'I'
        elif method == 'debug':
            methodShort = 'D'

        return time + ' ' + methodShort + ' ' + text

    def _processLogEvents(self):
        while True:
            try:
                event = json.loads(self.websocket.recv())
            except:
                self._logger.debug('BiDi WebSocket closed')
                return

            if 'id' in event and event['id'] == 1:
                self.initialLogsLock.release()
                continue

            if not 'method' in event or event['method'] != 'log.entryAdded':
                continue

            message = self._messageFromEvent(event)

            with self.logsLock:
                if self.realtimeLogsEnabled:
                    self._logger.debug(message)
                else:
                    self.pendingLogs.append(message)

    def clearLogs(self):
        """
        Clears, without printing, the logs received while realtime logs were not
        enabled.
        """

        with self.logsLock:
            self.pendingLogs = []

    def printLogs(self):
        """
        Prints the logs received while realtime logs were not enabled.

        The logs are cleared after printing them.
        """

        with self.logsLock:
            for log in self.pendingLogs:
                self._logger.debug(log)

            self.pendingLogs = []

    def setRealtimeLogsEnabled(self, realtimeLogsEnabled):
        """
        Enable or disable realtime logs.

        If logs are received while realtime logs are not enabled they can be
        printed using "printLogs()".
        """

        with self.logsLock:
            self.realtimeLogsEnabled = realtimeLogsEnabled


class SeleniumHelper:
    """
    Helper class to start a browser and execute scripts in it using WebDriver.

    The browser is expected to be available in the local system.
    """

    def __init__(self, parentLogger, acceptInsecureCerts):
        self._parentLogger = parentLogger
        self._logger = parentLogger.getChild('SeleniumHelper')

        self._acceptInsecureCerts = acceptInsecureCerts

        self.driver = None
        self.bidiLogsHelper = None

    def __del__(self):
        if self.driver:
            # The session must be explicitly quit to remove the temporary files
            # created in "/tmp".
            self.driver.quit()

    def startChrome(self, width, height, env, driverPath, browserPath):
        """
        Starts a Chrome instance.

        Will use Chromium if Google Chrome is not installed.

        :param width: the width of the browser window.
        :param height: the height of the browser window.
        :param env: the environment variables, including the display to start
                    the browser in.
        :param driverPath: the path to override the default chromedriver.
        :param browserPath: the path to override the default Google Chrome or
                            Chromium executable.
        """

        options = ChromeOptions()

        options.set_capability('acceptInsecureCerts', self._acceptInsecureCerts)

        # "webSocketUrl" is needed for BiDi.
        options.set_capability('webSocketUrl', True)

        options.add_argument('--use-fake-ui-for-media-stream')

        # Allow to play media without user interaction.
        options.add_argument('--autoplay-policy=no-user-gesture-required')

        options.add_argument('--kiosk')
        options.add_argument(f'--window-size={width},{height}')
        options.add_argument('--window-position=0,0')
        options.add_argument('--disable-infobars')
        options.add_experimental_option("excludeSwitches", ["enable-automation"])

        if disk_usage('/dev/shm').free < 2147483648:
            self._logger.info('Less than 2 GiB available in "/dev/shm", usage disabled')
            options.add_argument("--disable-dev-shm-usage")

        if disk_usage('/tmp').free < 134217728:
            self._logger.warning('Less than 128 MiB available in "/tmp", strange failures may occur')

        service = ChromeService(
            env=env,
            executable_path=driverPath,
        )

        if browserPath:
            options.binary_location = browserPath

        self.driver = ChromeDriver(
            options=options,
            service=service,
        )

        self.bidiLogsHelper = BiDiLogsHelper(self.driver, self._parentLogger)

    def startFirefox(self, width, height, env, driverPath, browserPath, localNetworkAccessSkipDomains):
        """
        Starts a Firefox instance.

        :param width: the width of the browser window.
        :param height: the height of the browser window.
        :param env: the environment variables, including the display to start
                    the browser in.
        :param driverPath: the path to override the default geckodriver.
        :param browserPath: the path to override the default Firefox executable.
        :param localNetworkAccessSkipDomains: comma-separated list of domains
                                              that should skip local network
                                              access checks.
        """

        options = FirefoxOptions()

        options.set_capability('acceptInsecureCerts', self._acceptInsecureCerts)

        # "webSocketUrl" is needed for BiDi; this should be set already by
        # default, but just in case.
        options.set_capability('webSocketUrl', True)
        # In Firefox < 101 BiDi protocol was not enabled by default, although it
        # works fine for getting the logs with Firefox 99, so it is explicitly
        # enabled.
        # https://bugzilla.mozilla.org/show_bug.cgi?id=1753997
        options.set_preference('remote.active-protocols', 3)

        options.set_preference('media.navigator.permission.disabled', True)

        # Allow to play media without user interaction.
        options.set_preference('media.autoplay.default', 0)

        # In Firefox >= 153, skip requesting permissions to access the local
        # network for the given source and target domains.
        options.set_preference('network.lna.skip-domains', localNetworkAccessSkipDomains)

        options.add_argument('--kiosk')
        options.add_argument(f'--width={width}')
        options.add_argument(f'--height={height}')

        if disk_usage('/tmp').free < 134217728:
            self._logger.warning('Less than 128 MiB available in "/tmp", strange failures may occur')

        service = FirefoxService(
            env=env,
            executable_path=driverPath,
        )

        if browserPath:
            options.binary_location = browserPath

        self.driver = FirefoxDriver(
            options=options,
            service=service,
        )

        self.bidiLogsHelper = BiDiLogsHelper(self.driver, self._parentLogger)

    def clearLogs(self):
        """
        Clears browser logs not printed yet.

        This does not affect the logs in the browser itself, only the ones
        received by the SeleniumHelper.
        """

        if self.bidiLogsHelper:
            self.bidiLogsHelper.clearLogs()
            return

        self.driver.get_log('browser')

    def printLogs(self):
        """
        Prints browser logs received since last print.

        These logs do not include realtime logs, as they are printed as soon as
        they are received.
        """

        if self.bidiLogsHelper:
            self.bidiLogsHelper.printLogs()
            return

        for log in self.driver.get_log('browser'):
            self._logger.debug(log['message'])

    def execute(self, script):
        """
        Executes the given script.

        If the script contains asynchronous code "executeAsync()" should be used
        instead to properly wait until the asynchronous code finished before
        returning.

        Technically Chrome (unlike Firefox) works as expected with something
        like "execute('await someFunctionCall(); await anotherFunctionCall()'",
        but "executeAsync" has to be used instead for something like
        "someFunctionReturningAPromise().then(() => { more code })").

        If realtime logs are available logs are printed as soon as they are
        received. Otherwise they will be printed once the script has finished.

        The value returned by the script will be in turn returned by this
        function; the type will be respected and adjusted as needed (so a
        JavaScript string is returned as a Python string, but a JavaScript
        object is returned as a Python dict). If nothing is returned by the
        script None will be returned.

        :return: the value returned by the script, or None
        """

        # Real time logs are enabled while the command is being executed.
        if self.bidiLogsHelper:
            self.printLogs()
            self.bidiLogsHelper.setRealtimeLogsEnabled(True)

        result = self.driver.execute_script(script)

        if self.bidiLogsHelper:
            # Give it some time to receive the last real time logs before
            # disabling them again.
            sleep(0.5)

            self.bidiLogsHelper.setRealtimeLogsEnabled(False)

        self.printLogs()

        return result

    def executeAsync(self, script):
        """
        Executes the given script asynchronously.

        This function should be used to execute JavaScript code that needs to
        wait for a promise to be fulfilled, either explicitly or through "await"
        calls.

        The script needs to explicitly signal that the execution has finished by
        calling "returnResolve()" (with or without a parameter). If
        "returnResolve()" is not called (no matter if with or without a
        parameter) the function will automatically return once all the root
        statements of the script were executed (which works as expected if using
        "await" calls, but not if the script includes something like
        "someFunctionReturningAPromise().then(() => { more code })"; in that
        case the script should be written as
        "someFunctionReturningAPromise().then(() => { more code; returnResolve() })").

        Similarly, exceptions thrown by a root statement (including "await"
        calls) will be propagated to the Python function. However, this does not
        work if the script includes something like
        "someFunctionReturningAPromise().catch(exception => { more code; throw exception })";
        in that case the script should be written as
        "someFunctionReturningAPromise().catch(exception => { more code; returnReject(exception) })".

        If realtime logs are available logs are printed as soon as they are
        received. Otherwise they will be printed once the script has finished.

        The value returned by the script will be in turn returned by this
        function; the type will be respected and adjusted as needed (so a
        JavaScript string is returned as a Python string, but a JavaScript
        object is returned as a Python dict). If nothing is returned by the
        script None will be returned.

        Note that the value returned by the script must be explicitly specified
        by calling "returnResolve(XXX)"; it is not possible to use "return XXX".

        :return: the value returned by the script, or None
        """

        # Real time logs are enabled while the command is being executed.
        if self.bidiLogsHelper:
            self.printLogs()
            self.bidiLogsHelper.setRealtimeLogsEnabled(True)

        # Add an explicit return point at the end of the script if none is
        # given.
        if re.search('returnResolve\\(.*\\)', script) is None:
            script += '; returnResolve()'

        # await is not valid in the root context in Firefox, so the script to be
        # executed needs to be wrapped in an async function.
        # Asynchronous scripts need to explicitly signal that they are finished
        # by invoking the callback injected as the last argument with a promise
        # and resolving or rejecting the promise.
        # https://w3c.github.io/webdriver/#dfn-execute-async-script
        script = 'promise = new Promise(async(returnResolve, returnReject) => { try { ' + script + ' } catch (exception) { returnReject(exception) } }); arguments[arguments.length - 1](promise)'

        result = self.driver.execute_async_script(script)

        if self.bidiLogsHelper:
            # Give it some time to receive the last real time logs before
            # disabling them again.
            sleep(0.5)

            self.bidiLogsHelper.setRealtimeLogsEnabled(False)

        self.printLogs()

        return result


# langage（2026-12-03）：録画の表示を話し方で自動で切り替える。
#  - 会議に入る処理の中ではブラウザに触れない（ここで表示を変えると録画係のブラウザが
#    固まり、録画が始まらなかった）。録画が始まってから別の流れ（_langageLoop）で行う
#  - 録画開始の10秒後、相手が1人以上いれば、まず全員を並べる表示（グリッド）にする
#  - そのあとは話し方で切り替える
#    - 直近40秒に3秒以上話した人が1人だけで、その人が20秒以上話していれば、
#      話している人を大きく映す表示（スピーカー）にする（話し合いはグリッドのまま）
#    - 直近20秒に3秒以上話した人が2人以上いれば、グリッドに戻す
#    - グリッドにしてから30秒、スピーカーにしてから15秒は切り替えない。画面共有の
#      あいだと、終わってからも同じ時間は切り替えない（共有中の表示は Talk に任せる）
#  - ログには切り替えとエラーだけを書く。名前・セッションIDは書かず P1, P2 … の番号で書く
#  - ブラウザが応答しなくなったら、その旨をログに出す
#  - 画面共有中の発表者の小窓（左上のカメラ）は録画に映さない（2026-12-07）
#  - 録画係の受け取りの接続（カメラ・画面共有）が4秒たってもつながらなければ、
#    同じ相手の映像をもう一度送ってもらう（2026-12-08）
#  - 録画開始の10秒後にすでに画面共有が始まっていたら、グリッドにせず共有の表示のままにする（2026-12-08）
LANGAGE_WATCH_SCRIPT = r'''
    if (window.__langage) {
        return 'watch already installed'
    }
    // 画面共有中の発表者の小窓（カメラ）を録画に映さない（langage 2026-12-07）
    if (!document.getElementById('langage-hide-presenter')) {
        const style = document.createElement('style')
        style.id = 'langage-hide-presenter'
        style.textContent = '.presenter-overlay__container { display: none !important; }'
        document.head.appendChild(style)
    }
    const t0 = Date.now()
    const w = { log: [], models: () => -1 }
    window.__langage = w
    const push = (text) => {
        w.log.push(Math.round((Date.now() - t0) / 1000) + 's ' + text)
        if (w.log.length > 1000) {
            w.log.splice(0, 500)
        }
    }
    w.push = push

    // 画面のエラーは最初の20件だけ書く
    let notices = 0
    const notice = (text) => {
        if (notices < 20) {
            notices++
            push(text)
        }
    }
    window.addEventListener('error', (event) => notice('page error: ' + String(event.message).slice(0, 300)))
    window.addEventListener('unhandledrejection', (event) => notice('unhandled rejection: ' + String(event.reason).slice(0, 300)))
    const originalWarn = console.warn
    console.warn = function(...args) {
        try {
            const text = args.map((arg) => String(arg)).join(' ')
            if (/Vue|recursive|Maximum/i.test(text)) {
                notice('warn: ' + text.slice(0, 300))
            }
        } catch (exception) {
        }
        return originalWarn.apply(this, args)
    }

    const ids = new Map()
    const label = (sid) => {
        if (!ids.has(sid)) {
            ids.set(sid, 'P' + (ids.size + 1))
        }
        return ids.get(sid)
    }
    const findCallView = (vnode, depth) => {
        if (!vnode || depth > 80) {
            return null
        }
        const c = vnode.component
        if (c) {
            if (c.setupState && 'callParticipantModels' in c.setupState) {
                return c
            }
            return findCallView(c.subTree, depth + 1)
        }
        if (Array.isArray(vnode.children)) {
            for (const child of vnode.children) {
                const found = findCallView(child, depth + 1)
                if (found) {
                    return found
                }
            }
        }
        return null
    }
    let callViewComponent = null
    const models = () => {
        if (!callViewComponent) {
            callViewComponent = findCallView(OCA.Talk.instance.$.subTree, 0)
            if (callViewComponent) {
                push('CallView found')
            }
        }
        return callViewComponent ? (callViewComponent.setupState.callParticipantModels || []) : null
    }
    w.models = () => {
        const list = models()
        return list ? list.length : -1
    }

    const pinia = OCA.Talk.instance && OCA.Talk.instance.$pinia
    const callView = pinia && pinia._s && pinia._s.get('callView')

    // 自動の切り替え（w.auto は切り替えの予約のときに true になる）
    const GRID_WINDOW = 20000
    const SOLO_WINDOW = 40000
    const TURN_MIN = 3
    const SOLO_MIN = 20
    const HOLD_GRID = 30000
    const HOLD_SPEAKER = 15000
    w.auto = false
    w.lastSwitch = 0
    const samples = new Map()
    const recentCounts = (time, windowMs) => {
        const counts = []
        for (const [who, times] of samples) {
            while (times.length && time - times[0] > SOLO_WINDOW) {
                times.shift()
            }
            const count = times.filter((t) => time - t <= windowMs).length
            if (count) {
                counts.push([who, count])
            }
        }
        return counts.sort((a, b) => b[1] - a[1])
    }
    const decide = (list, screen, time) => {
        if (!w.auto || !callView) {
            return
        }
        if (screen) {
            w.lastSwitch = time
            return
        }
        if (time - w.lastSwitch < (callView.isGrid ? HOLD_GRID : HOLD_SPEAKER)) {
            return
        }
        const turns = recentCounts(time, callView.isGrid ? SOLO_WINDOW : GRID_WINDOW).filter((c) => c[1] >= TURN_MIN)
        let want = null
        if (callView.isGrid && turns.length === 1 && turns[0][1] >= SOLO_MIN) {
            want = false
        } else if (!callView.isGrid && turns.length >= 2) {
            want = true
        }
        if (want === null) {
            return
        }
        w.lastSwitch = time
        push('auto: ' + (want ? 'grid' : 'speaker') + ' (' + turns.map((c) => c[0] + ' ' + c[1] + 's').join(', ') + ')')
        try {
            callView.setCallViewMode({ token: w.token, isGrid: want })
            if (callView.isGrid !== want) {
                push('auto: NOT applied, isGrid=' + callView.isGrid)
            }
        } catch (exception) {
            push('auto error: ' + exception)
        }
    }

    // つなぎ直し（langage 2026-12-08）：録画係の受け取りの接続（カメラ・画面共有）が
    // 4秒たってもつながらないときは、同じ相手の映像をもう一度送ってもらう（つながるときは1秒以内）。
    // Talk は画面共有の受け取りが失敗しても自分ではつなぎ直さないため。
    // 1つの相手につき5回まで。つながったら、または最後の頼み直しから60秒たったら数え直す。
    const stuckSince = new WeakMap()
    const retries = new Map()
    const STUCK_MS = 4000
    const RETRY_MAX = 5
    const watchPeer = (peer, time, who) => {
        if (!peer || !peer.pc) {
            return
        }
        const ice = peer.pc.iceConnectionState
        if (ice !== 'new' && ice !== 'checking') {
            stuckSince.delete(peer)
            if (ice === 'connected' || ice === 'completed') {
                retries.delete(peer.id + '/' + peer.type)
            }
            return
        }
        if (!stuckSince.has(peer)) {
            stuckSince.set(peer, time)
            return
        }
        if (time - stuckSince.get(peer) < STUCK_MS) {
            return
        }
        const key = peer.id + '/' + peer.type
        const last = retries.get(key)
        const count = last && time - last.time < 60000 ? last.count : 0
        stuckSince.set(peer, time)
        if (count >= RETRY_MAX) {
            return
        }
        retries.set(key, { count: count + 1, time: time })
        try {
            OCA.Talk.SimpleWebRTC.connection.requestOffer(peer.id, peer.type)
            push('retry ' + peer.type + ' ' + who + ' #' + (count + 1) + ' (ice=' + ice + ')')
        } catch (exception) {
            push('retry error: ' + exception)
        }
    }

    let errorLogged = false
    setInterval(() => {
        try {
            const list = models()
            const time = Date.now()
            let screen = false
            if (list) {
                for (const m of list) {
                    if (m.attributes.screen) {
                        screen = true
                    }
                    if (m.attributes.speaking) {
                        const who = label(m.attributes.nextcloudSessionId)
                        if (!samples.has(who)) {
                            samples.set(who, [])
                        }
                        samples.get(who).push(time)
                    }
                    watchPeer(m.attributes.peer, time, label(m.attributes.nextcloudSessionId))
                    watchPeer(m.attributes.screenPeer, time, label(m.attributes.nextcloudSessionId))
                }
                decide(list, screen, time)
            }
        } catch (exception) {
            if (!errorLogged) {
                errorLogged = true
                push('watch error: ' + exception)
            }
        }
    }, 1000)

    return 'watch installed; callView store ' + (callView ? 'found' : 'NOT found')
'''

# 見張りがためた記録を受け取る（読むだけ）。
LANGAGE_PUMP_SCRIPT = r'''
    const w = window.__langage
    if (!w) {
        return { lines: ['watch missing'], models: -1 }
    }
    return { lines: w.log.splice(0), models: w.models() }
'''

# グリッドへの切り替えを「あとで」行うよう予約するだけで、すぐ返る。
# 切り替えで画面が固まっても、この呼び出しは止まらない。
LANGAGE_SWITCH_SCRIPT = r'''
    const w = window.__langage
    const pinia = OCA.Talk.instance && OCA.Talk.instance.$pinia
    const callView = pinia && pinia._s && pinia._s.get('callView')
    if (!w || !callView) {
        return 'NOT scheduled (watch or callView store missing)'
    }
    setTimeout(() => {
        try {
            if (callView.presentationStarted) {
                // 共有中はグリッドにしない。共有が終わったら Talk がグリッドに戻すよう「前の表示」をグリッドにしておく（langage 2026-12-08）
                callView.lastIsGrid = true
                w.push('grid deferred (presentation on), auto on')
            } else {
                callView.setCallViewMode({ token: '__TOKEN__', isGrid: true })
                w.push('grid on, auto on (isGrid=' + callView.isGrid + ')')
            }
            w.token = '__TOKEN__'
            w.lastSwitch = Date.now()
            w.auto = true
        } catch (exception) {
            w.push('switch error: ' + exception)
        }
    }, 0)
    return 'scheduled'
'''

class Participant():
    """
    Wrapper for a real participant in Talk.

    This wrapper exposes functions to use a real participant in a browser.
    """

    def __init__(self, browser, nextcloudUrl, width, height, env, driverPath, browserPath, parentLogger):
        """
        Starts a real participant in the given Nextcloud URL using the given
        browser.

        :param browser: currently only "firefox" is supported.
        :param nextcloudUrl: the URL of the Nextcloud instance to start the real
            participant in.
        :param width: the width of the browser window.
        :param height: the height of the browser window.
        :param env: the environment variables, including the display to start
                    the browser in.
        :param driverPath: the path to override the default Selenium driver.
        :param browserPath: the path to override the default browser executable.
        :param parentLogger: the parent logger to get a child from.
        """

        # URL should not contain a trailing '/', as that could lead to a double
        # '/' which may prevent Talk UI from loading as expected.
        self.nextcloudUrl = nextcloudUrl.rstrip('/')

        acceptInsecureCerts = config.getBackendSkipVerify(self.nextcloudUrl)

        self.seleniumHelper = SeleniumHelper(parentLogger, acceptInsecureCerts)

        if browser == 'chrome':
            self.seleniumHelper.startChrome(width, height, env, driverPath, browserPath)
        elif browser == 'firefox':
            # Allow the Nextcloud server to access any local device (for
            # example, the signaling server).
            nextcloudDomain = urlparse(nextcloudUrl).hostname
            localNetworkAccessSkipDomains = nextcloudDomain

            self.seleniumHelper.startFirefox(width, height, env, driverPath, browserPath, localNetworkAccessSkipDomains)
        else:
            raise Exception('Invalid browser: ' + browser)

    def joinCall(self, token):
        """
        Joins the call in the room with the given token.

        The participant will join as an internal client of the signaling server.

        :param token: the token of the room to join.
        """

        self.seleniumHelper.driver.get(self.nextcloudUrl + '/index.php/call/' + token + '/recording')

        secret = config.getBackendSecret(self.nextcloudUrl)
        if secret is None:
            raise Exception(f"No configured backend secret for {self.nextcloudUrl}")

        random = token_urlsafe(64)
        hmacValue = hmac.new(secret.encode(), random.encode(), hashlib.sha256)

        # If there are several signaling servers configured in Nextcloud the
        # signaling settings can change between different calls, so they need to
        # be got just once. The scripts are executed in their own scope, so
        # values have to be stored in the window object to be able to use them
        # later in another script.
        settings = self.seleniumHelper.executeAsync(f'''
            window.signalingSettings = await OCA.Talk.signalingGetSettingsForRecording('{token}', '{random}', '{hmacValue.hexdigest()}')
            returnResolve(window.signalingSettings)
        ''')

        secret = config.getSignalingSecret(settings['server'])
        if secret is None:
            raise Exception(f"No configured signaling secret for {settings['server']}")

        random = token_urlsafe(64)
        hmacValue = hmac.new(secret.encode(), random.encode(), hashlib.sha256)

        self.seleniumHelper.executeAsync(f'''
            await OCA.Talk.signalingJoinCallForRecording(
                '{token}',
                window.signalingSettings,
                {{
                    random: '{random}',
                    token: '{hmacValue.hexdigest()}',
                    backend: '{self.nextcloudUrl}',
                }}
            )
        ''')

        # langage: 会議に入る処理の中ではブラウザに触れない。見張りを置くのも
        # グリッドへの切り替えも、録画が始まってから別の流れ（_langageLoop）で行う。
        self._langageLogger = self.seleniumHelper._logger
        self._langageToken = token
        self._langageStop = threading.Event()
        self._langageLock = threading.Lock()
        self._langageBusySince = None
        threading.Thread(target=self._langageLoop, daemon=True).start()
        threading.Thread(target=self._langageWatchdog, daemon=True).start()

    def _langageLoop(self):
        """
        langage: 見張り（読むだけ）を置き、2秒ごとに見張りの記録をログへ写す。
        録画が始まって10秒たち、相手が1人以上いれば（相手の数がわからなければ
        20秒たてば）グリッドに切り替える。
        """

        self._langageBusySince = monotonic()
        try:
            with self._langageLock:
                result = self.seleniumHelper.driver.execute_script(LANGAGE_WATCH_SCRIPT)
            self._langageLogger.info(f'langage: {result}')
        except Exception as exception:
            self._langageLogger.warning(f'langage: watch NOT installed ({exception})')
            return
        finally:
            self._langageBusySince = None

        started = monotonic()
        switched = False
        while not self._langageStop.wait(2):
            self._langageBusySince = monotonic()
            try:
                with self._langageLock:
                    data = self.seleniumHelper.driver.execute_script(LANGAGE_PUMP_SCRIPT)
            except Exception as exception:
                self._langageLogger.warning(f'langage: could not read the watch ({exception})')
                return
            finally:
                self._langageBusySince = None

            data = data or {}
            for line in data.get('lines') or []:
                self._langageLogger.info(f'langage: {line}')

            if switched:
                continue

            elapsed = monotonic() - started
            models = data.get('models', -1)
            if (elapsed >= 10 and models >= 1) or (elapsed >= 20 and models < 0):
                self._langageLogger.info(f'langage: switching to grid (models={models})')
                try:
                    with self._langageLock:
                        result = self.seleniumHelper.driver.execute_script(
                            LANGAGE_SWITCH_SCRIPT.replace('__TOKEN__', self._langageToken)
                        )
                    self._langageLogger.info(f'langage: switch {result}')
                except Exception as exception:
                    self._langageLogger.warning(f'langage: switch NOT scheduled ({exception})')
                switched = True

    def _langageWatchdog(self):
        """
        langage: 見張りの記録を読む呼び出しが10秒以上返ってこなければ、
        録画係のブラウザが応答していないとログに出す（1回だけ）。
        """

        reported = False
        while not self._langageStop.wait(5):
            busySince = self._langageBusySince
            if busySince is not None and not reported and monotonic() - busySince > 10:
                self._langageLogger.warning(f'langage: recording browser NOT responding for {int(monotonic() - busySince)} s')
                reported = True

    def disconnect(self):
        """
        Disconnects from the signaling server.
        """

        # langage: 見張りを止める（ブラウザが固まっていても待ち続けない）
        if getattr(self, '_langageStop', None):
            self._langageStop.set()
            if self._langageLock.acquire(timeout=2):
                self._langageLock.release()

        self.seleniumHelper.execute('''
            OCA.Talk.signalingKill()
        ''')
