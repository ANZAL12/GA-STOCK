package com.globalagencies.godown_scanner

import android.Manifest
import android.content.Context
import android.content.Intent
import android.content.pm.PackageManager
import android.net.Uri
import android.os.Build
import android.os.Bundle
import android.os.Handler
import android.os.Looper
import android.os.PowerManager
import android.os.SystemClock
import android.provider.Settings
import android.view.KeyCharacterMap
import android.view.KeyEvent
import android.view.View
import android.view.ViewGroup
import android.view.WindowManager
import android.widget.FrameLayout
import androidx.core.app.ActivityCompat
import androidx.core.app.NotificationManagerCompat
import androidx.core.content.ContextCompat
import io.flutter.embedding.android.FlutterActivity
import io.flutter.embedding.engine.FlutterEngine
import io.flutter.plugin.common.MethodChannel

class MainActivity : FlutterActivity() {
    companion object {
        // Linux / USB HID scancode tables matching "Keyboard Language: USA (Default)"
        private val US_NORMAL = HashMap<Int, Char>().apply {
            "1234567890".forEachIndexed { i, c -> put(2 + i, c) }
            "qwertyuiop".forEachIndexed { i, c -> put(16 + i, c) }
            "asdfghjkl".forEachIndexed { i, c -> put(30 + i, c) }
            "zxcvbnm".forEachIndexed { i, c -> put(44 + i, c) }
            put(12, '-'); put(13, '='); put(26, '['); put(27, ']'); put(39, ';'); put(40, '\'')
            put(41, '`'); put(43, '\\'); put(51, ','); put(52, '.'); put(53, '/'); put(57, ' ')
            // Physical keypad scancodes
            put(71, '7'); put(72, '8'); put(73, '9'); put(74, '-')
            put(75, '4'); put(76, '5'); put(77, '6'); put(78, '+')
            put(79, '1'); put(80, '2'); put(81, '3')
            put(82, '0'); put(83, '.'); put(55, '*'); put(98, '/')
        }

        private val US_SHIFTED = HashMap<Int, Char>().apply {
            "!@#$%^&*()".forEachIndexed { i, c -> put(2 + i, c) }
            "QWERTYUIOP".forEachIndexed { i, c -> put(16 + i, c) }
            "ASDFGHJKL".forEachIndexed { i, c -> put(30 + i, c) }
            "ZXCVBNM".forEachIndexed { i, c -> put(44 + i, c) }
            put(12, '_'); put(13, '+'); put(26, '{'); put(27, '}'); put(39, ':'); put(40, '"')
            put(41, '~'); put(43, '|'); put(51, '<'); put(52, '>'); put(53, '?'); put(57, ' ')
            // Physical keypad scancodes
            put(71, '7'); put(72, '8'); put(73, '9'); put(74, '-')
            put(75, '4'); put(76, '5'); put(77, '6'); put(78, '+')
            put(79, '1'); put(80, '2'); put(81, '3')
            put(82, '0'); put(83, '.'); put(55, '*'); put(98, '/')
        }
    }

    private inner class ScannerPreImeFrameLayout(context: Context) : FrameLayout(context) {
        override fun dispatchKeyEventPreIme(event: KeyEvent): Boolean {
            if (handleScannerKeyEvent(event)) {
                return true
            }
            return super.dispatchKeyEventPreIme(event)
        }
    }

    private val VOLUME_CHANNEL = "com.globalagencies.godown_scanner/volume_key"
    private val SCANNER_CHANNEL = "com.globalagencies.godown_scanner/scanner"
    private val BG_SYNC_CHANNEL = "com.globalagencies.godown_scanner/background_sync"

    private var volumeChannel: MethodChannel? = null
    private var scannerChannel: MethodChannel? = null
    private var bgSyncChannel: MethodChannel? = null

    private var isInterceptingVolume = false
    private var isVolumePressed = false

    private var isScannerEnabled = true
    private val scannerBuffer = StringBuilder()
    private var lastKeystrokeEventTime: Long = 0L
    private var lastBurstEndEventTime: Long = 0L
    private var hasTerminatorInBurst = false
    private var droppedCharCount = 0
    private val mainHandler = Handler(Looper.getMainLooper())
    private var burstRunnable: Runnable? = null

    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        // Ensure Android soft keyboard stays hidden until user taps an input, while preserving adjustResize
        window.setSoftInputMode(
            WindowManager.LayoutParams.SOFT_INPUT_STATE_ALWAYS_HIDDEN or
                WindowManager.LayoutParams.SOFT_INPUT_ADJUST_RESIZE
        )
    }

    override fun setContentView(view: View?) {
        if (view != null && view !is ScannerPreImeFrameLayout) {
            val wrapper = ScannerPreImeFrameLayout(this).apply {
                addView(
                    view,
                    ViewGroup.LayoutParams(
                        ViewGroup.LayoutParams.MATCH_PARENT,
                        ViewGroup.LayoutParams.MATCH_PARENT
                    )
                )
            }
            super.setContentView(wrapper)
        } else {
            super.setContentView(view)
        }
    }

    override fun setContentView(view: View?, params: ViewGroup.LayoutParams?) {
        if (view != null && view !is ScannerPreImeFrameLayout) {
            val wrapper = ScannerPreImeFrameLayout(this).apply {
                addView(
                    view,
                    ViewGroup.LayoutParams(
                        ViewGroup.LayoutParams.MATCH_PARENT,
                        ViewGroup.LayoutParams.MATCH_PARENT
                    )
                )
            }
            super.setContentView(wrapper, params)
        } else {
            super.setContentView(view, params)
        }
    }

    override fun configureFlutterEngine(flutterEngine: FlutterEngine) {
        super.configureFlutterEngine(flutterEngine)

        // 1. Volume button channel (for hold-to-scan on physical camera triggers)
        volumeChannel = MethodChannel(flutterEngine.dartExecutor.binaryMessenger, VOLUME_CHANNEL)
        volumeChannel?.setMethodCallHandler { call, result ->
            when (call.method) {
                "enable" -> {
                    isInterceptingVolume = true
                    result.success(true)
                }
                "disable" -> {
                    isInterceptingVolume = false
                    isVolumePressed = false
                    result.success(true)
                }
                else -> result.notImplemented()
            }
        }

        // 2. Hardware scanner channel (native Pre-IME zero-latency interceptor)
        scannerChannel = MethodChannel(flutterEngine.dartExecutor.binaryMessenger, SCANNER_CHANNEL)
        scannerChannel?.setMethodCallHandler { call, result ->
            when (call.method) {
                "setEnabled" -> {
                    isScannerEnabled = call.argument<Boolean>("enabled") ?: true
                    result.success(true)
                }
                "setImeBypass" -> {
                    val enabled = call.argument<Boolean>("enabled") ?: false
                    if (enabled) {
                        window.addFlags(WindowManager.LayoutParams.FLAG_ALT_FOCUSABLE_IM)
                    } else {
                        window.clearFlags(WindowManager.LayoutParams.FLAG_ALT_FOCUSABLE_IM)
                    }
                    result.success(true)
                }
                "clearBuffer" -> {
                    clearScannerBuffer()
                    currentFocus?.let { view ->
                        val imm = getSystemService(Context.INPUT_METHOD_SERVICE) as? android.view.inputmethod.InputMethodManager
                        imm?.hideSoftInputFromWindow(view.windowToken, 0)
                    }
                    result.success(true)
                }
                else -> result.notImplemented()
            }
        }

        // 3. Background live sync channel (starts/stops persistent Android Foreground Service)
        bgSyncChannel = MethodChannel(flutterEngine.dartExecutor.binaryMessenger, BG_SYNC_CHANNEL)
        TallyBackgroundSyncService.onCacheUpdatedCallback = { eventType ->
            bgSyncChannel?.invokeMethod("onCacheUpdated", eventType)
        }
        bgSyncChannel?.setMethodCallHandler { call, result ->
            when (call.method) {
                "startService" -> {
                    requestNotificationPermissionIfNeeded()
                    TallyBackgroundSyncService.startIfAuthenticated(this)
                    result.success(true)
                }
                "stopService" -> {
                    TallyBackgroundSyncService.stop(this)
                    result.success(true)
                }
                "areNotificationsEnabled" -> {
                    val enabled = NotificationManagerCompat.from(this).areNotificationsEnabled()
                    result.success(enabled)
                }
                "requestNotificationPermission" -> {
                    requestNotificationPermissionIfNeeded()
                    result.success(NotificationManagerCompat.from(this).areNotificationsEnabled())
                }
                "openNotificationSettings" -> {
                    try {
                        val intent = if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.O) {
                            Intent(Settings.ACTION_CHANNEL_NOTIFICATION_SETTINGS).apply {
                                putExtra(Settings.EXTRA_APP_PACKAGE, packageName)
                                putExtra(Settings.EXTRA_CHANNEL_ID, "ga_scanner_new_bill_channel")
                            }
                        } else {
                            Intent(Settings.ACTION_APP_NOTIFICATION_SETTINGS).apply {
                                putExtra(Settings.EXTRA_APP_PACKAGE, packageName)
                            }
                        }
                        startActivity(intent)
                    } catch (_: Exception) {
                        try {
                            val fallback = Intent(Settings.ACTION_APPLICATION_DETAILS_SETTINGS).apply {
                                data = Uri.parse("package:$packageName")
                            }
                            startActivity(fallback)
                        } catch (_: Exception) {}
                    }
                    result.success(true)
                }
                "isIgnoringBatteryOptimizations" -> {
                    if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.M) {
                        val pm = getSystemService(Context.POWER_SERVICE) as? PowerManager
                        result.success(pm?.isIgnoringBatteryOptimizations(packageName) ?: true)
                    } else {
                        result.success(true)
                    }
                }
                "requestIgnoreBatteryOptimizations" -> {
                    if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.M) {
                        try {
                            val intent = Intent(Settings.ACTION_REQUEST_IGNORE_BATTERY_OPTIMIZATIONS).apply {
                                data = Uri.parse("package:$packageName")
                            }
                            startActivity(intent)
                        } catch (_: Exception) {}
                    }
                    result.success(true)
                }
                else -> result.notImplemented()
            }
        }
    }

    private fun requestNotificationPermissionIfNeeded() {
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.TIRAMISU) {
            if (ContextCompat.checkSelfPermission(this, Manifest.permission.POST_NOTIFICATIONS)
                != PackageManager.PERMISSION_GRANTED
            ) {
                ActivityCompat.requestPermissions(
                    this,
                    arrayOf(Manifest.permission.POST_NOTIFICATIONS),
                    5001
                )
            }
        }
    }

    private fun notifyScanReceiving(active: Boolean, length: Int) {
        runOnUiThread {
            try {
                scannerChannel?.invokeMethod(
                    "onScanReceiving",
                    mapOf("active" to active, "length" to length)
                )
            } catch (_: Exception) {}
        }
    }

    private fun clearScannerBuffer() {
        burstRunnable?.let { mainHandler.removeCallbacks(it) }
        burstRunnable = null
        val hadData = scannerBuffer.isNotEmpty()
        scannerBuffer.setLength(0)
        lastKeystrokeEventTime = 0L
        hasTerminatorInBurst = false
        droppedCharCount = 0
        if (hadData) {
            notifyScanReceiving(false, 0)
        }
    }

    private fun finalizeScannerBurst() {
        burstRunnable?.let { mainHandler.removeCallbacks(it) }
        burstRunnable = null
        lastKeystrokeEventTime = 0L
        lastBurstEndEventTime = SystemClock.uptimeMillis()
        val terminated = hasTerminatorInBurst
        hasTerminatorInBurst = false
        val dropped = droppedCharCount
        droppedCharCount = 0

        val raw = scannerBuffer.toString()
        scannerBuffer.setLength(0)
        notifyScanReceiving(false, 0)

        if (raw.isBlank()) return

        if (dropped > 0) {
            runOnUiThread {
                scannerChannel?.invokeMethod(
                    "onScanCorrupted",
                    "Incomplete scan ($dropped character(s) lost) — please scan again."
                )
            }
            return
        }

        val lines = raw.split(Regex("[\r\n]+"))
        for (line in lines) {
            val clean = line.replace(Regex("[\\x00-\\x1F\\x7F-\\x9F]"), "").trim().uppercase()
            // Require >= 4 chars when burst ended by timeout without Enter to avoid stray fragments;
            // allow >= 2 chars when explicitly terminated by Enter/CR/LF.
            val minLen = if (terminated) 2 else 4
            if (clean.length >= minLen) {
                runOnUiThread {
                    scannerChannel?.invokeMethod("onBarcodeScanned", clean)
                }
            }
        }
    }

    private fun scheduleBurstCompletion(delayMs: Long) {
        burstRunnable?.let { mainHandler.removeCallbacks(it) }
        burstRunnable = Runnable { finalizeScannerBurst() }
        mainHandler.postDelayed(burstRunnable!!, delayMs)
    }

    private fun determineQuietWindow(eventTime: Long): Long {
        if (hasTerminatorInBurst) {
            return 50L
        }
        val cold = lastBurstEndEventTime == 0L || (eventTime - lastBurstEndEventTime > 5000L)
        return when {
            cold || scannerBuffer.length < 6 -> 2000L
            else -> 1000L
        }
    }

    override fun dispatchKeyEvent(event: KeyEvent): Boolean {
        if (handleScannerKeyEvent(event)) {
            return true
        }
        return super.dispatchKeyEvent(event)
    }

    private fun handleScannerKeyEvent(event: KeyEvent): Boolean {
        // A. Volume button interception
        if (isInterceptingVolume) {
            val keyCode = event.keyCode
            if (keyCode == KeyEvent.KEYCODE_VOLUME_UP || keyCode == KeyEvent.KEYCODE_VOLUME_DOWN) {
                when (event.action) {
                    KeyEvent.ACTION_DOWN -> {
                        if (!isVolumePressed) {
                            isVolumePressed = true
                            volumeChannel?.invokeMethod("onVolumeKeyDown", null)
                        }
                        return true
                    }
                    KeyEvent.ACTION_UP -> {
                        isVolumePressed = false
                        volumeChannel?.invokeMethod("onVolumeKeyUp", null)
                        return true
                    }
                }
            }
        }

        // B. Hardware scanner interception
        if (!isScannerEnabled) {
            return false
        }

        val keyCode = event.keyCode

        // Allow volume keys to adjust volume when not in volume trigger mode
        if (keyCode == KeyEvent.KEYCODE_VOLUME_UP || keyCode == KeyEvent.KEYCODE_VOLUME_DOWN) {
            return false
        }

        // Never intercept on-screen soft keyboard events or editing/navigation keys (e.g. Backspace)
        val isVirtualSoftKey = (event.flags and KeyEvent.FLAG_SOFT_KEYBOARD) != 0 ||
            event.deviceId == KeyCharacterMap.VIRTUAL_KEYBOARD
        if (isVirtualSoftKey || isEditingOrNavKey(keyCode)) {
            return false
        }

        // Consume UP events for scanner keys; detect Android FLAG_CANCELED (e.g. USB/focus reset mid-burst)
        if (event.action == KeyEvent.ACTION_UP) {
            if ((event.flags and KeyEvent.FLAG_CANCELED) != 0 && scannerBuffer.isNotEmpty()) {
                droppedCharCount++
            }
            return isPotentialScannerKey(event)
        }

        // Handle ACTION_MULTIPLE (sent by some USB wedges or Android barcode drivers)
        if (event.action == KeyEvent.ACTION_MULTIPLE) {
            val characters = event.characters
            if (!characters.isNullOrEmpty()) {
                val evTime = event.eventTime
                if (lastKeystrokeEventTime != 0L && evTime - lastKeystrokeEventTime > 4000L) {
                    scannerBuffer.setLength(0)
                    hasTerminatorInBurst = false
                    droppedCharCount = 0
                }
                lastKeystrokeEventTime = evTime
                val prevLen = scannerBuffer.length
                scannerBuffer.append(characters)
                if (characters.contains('\n') || characters.contains('\r')) {
                    hasTerminatorInBurst = true
                }
                if (prevLen == 0 || hasTerminatorInBurst || scannerBuffer.length % 4 == 0) {
                    notifyScanReceiving(true, scannerBuffer.length)
                }
                scheduleBurstCompletion(determineQuietWindow(evTime))
                return true
            }
        }

        if (event.action != KeyEvent.ACTION_DOWN) {
            return false
        }

        if ((event.flags and KeyEvent.FLAG_CANCELED) != 0 && scannerBuffer.isNotEmpty()) {
            droppedCharCount++
            return isPotentialScannerKey(event)
        }

        // Ignore Android key-repeat events (delayed HID ACTION_UP would otherwise duplicate chars)
        if (event.repeatCount > 0) {
            return true
        }

        // Ignore modifier-only keys (Shift, Ctrl, Alt, CapsLock, NumLock) — rely on per-event metaState
        if (isModifierKey(keyCode)) {
            return true
        }

        // Escape: cancel and clear
        if (keyCode == KeyEvent.KEYCODE_ESCAPE) {
            clearScannerBuffer()
            return true
        }

        val evTime = event.eventTime
        if (lastKeystrokeEventTime != 0L && evTime - lastKeystrokeEventTime > 4000L) {
            scannerBuffer.setLength(0)
            hasTerminatorInBurst = false
            droppedCharCount = 0
        }

        // Check for Terminator Keys (Enter / Numpad Enter / \n / \r)
        val isTerminator = (keyCode == KeyEvent.KEYCODE_ENTER ||
            keyCode == KeyEvent.KEYCODE_NUMPAD_ENTER ||
            event.scanCode == 28 ||
            event.scanCode == 96 ||
            event.unicodeChar == '\n'.code ||
            event.unicodeChar == '\r'.code)

        if (isTerminator) {
            lastKeystrokeEventTime = evTime
            hasTerminatorInBurst = true
            scannerBuffer.append('\n')
            notifyScanReceiving(true, scannerBuffer.length)
            // Short 50ms settle window after Enter/CR/LF to catch trailing CR+LF pair cleanly
            scheduleBurstCompletion(50L)
            return true
        }

        // Handle multi-char string if provided on ACTION_DOWN, otherwise single character extraction
        val rawChars = event.characters
        if (!rawChars.isNullOrEmpty()) {
            lastKeystrokeEventTime = evTime
            val prevLen = scannerBuffer.length
            scannerBuffer.append(rawChars)
            if (rawChars.contains('\n') || rawChars.contains('\r')) {
                hasTerminatorInBurst = true
            }
            if (prevLen == 0 || hasTerminatorInBurst || scannerBuffer.length % 4 == 0) {
                notifyScanReceiving(true, scannerBuffer.length)
            }
            scheduleBurstCompletion(determineQuietWindow(evTime))
            return true
        }

        // Extract single character (scanCode US table first, then fallback)
        val char = extractChar(event)
        if (char != null) {
            lastKeystrokeEventTime = evTime
            val prevLen = scannerBuffer.length
            scannerBuffer.append(char)
            if (prevLen == 0 || scannerBuffer.length % 4 == 0) {
                notifyScanReceiving(true, scannerBuffer.length)
            }
            scheduleBurstCompletion(determineQuietWindow(evTime))
            return true
        }

        // Track dropped keys instead of silently accepting a truncated barcode
        if (isPotentialScannerKey(event)) {
            droppedCharCount++
            lastKeystrokeEventTime = evTime
            scheduleBurstCompletion(determineQuietWindow(evTime))
            return true
        }

        return false
    }

    private fun isPotentialScannerKey(event: KeyEvent): Boolean {
        val keyCode = event.keyCode
        if (keyCode == KeyEvent.KEYCODE_ENTER || keyCode == KeyEvent.KEYCODE_NUMPAD_ENTER || keyCode == KeyEvent.KEYCODE_TAB) return true
        if (keyCode in KeyEvent.KEYCODE_0..KeyEvent.KEYCODE_9) return true
        if (keyCode in KeyEvent.KEYCODE_A..KeyEvent.KEYCODE_Z) return true
        if (keyCode in KeyEvent.KEYCODE_NUMPAD_0..KeyEvent.KEYCODE_NUMPAD_9) return true
        if (isModifierKey(keyCode)) return true
        if (event.isPrintingKey) return true
        if (event.scanCode in US_NORMAL || event.scanCode == 28 || event.scanCode == 96 || event.scanCode == 15) return true
        if (keyCode == KeyEvent.KEYCODE_MINUS || keyCode == KeyEvent.KEYCODE_SLASH ||
            keyCode == KeyEvent.KEYCODE_PERIOD || keyCode == KeyEvent.KEYCODE_SPACE ||
            keyCode == KeyEvent.KEYCODE_EQUALS || keyCode == KeyEvent.KEYCODE_SEMICOLON ||
            keyCode == KeyEvent.KEYCODE_COMMA || keyCode == KeyEvent.KEYCODE_BACKSLASH ||
            keyCode == KeyEvent.KEYCODE_GRAVE || keyCode == KeyEvent.KEYCODE_LEFT_BRACKET ||
            keyCode == KeyEvent.KEYCODE_RIGHT_BRACKET || keyCode == KeyEvent.KEYCODE_APOSTROPHE ||
            keyCode == KeyEvent.KEYCODE_STAR || keyCode == KeyEvent.KEYCODE_POUND ||
            keyCode == KeyEvent.KEYCODE_AT || keyCode == KeyEvent.KEYCODE_PLUS) return true
        return false
    }

    private fun isEditingOrNavKey(keyCode: Int): Boolean {
        return keyCode == KeyEvent.KEYCODE_DEL ||
            keyCode == KeyEvent.KEYCODE_FORWARD_DEL ||
            keyCode == KeyEvent.KEYCODE_DPAD_LEFT ||
            keyCode == KeyEvent.KEYCODE_DPAD_RIGHT ||
            keyCode == KeyEvent.KEYCODE_DPAD_UP ||
            keyCode == KeyEvent.KEYCODE_DPAD_DOWN ||
            keyCode == KeyEvent.KEYCODE_MOVE_HOME ||
            keyCode == KeyEvent.KEYCODE_MOVE_END ||
            keyCode == KeyEvent.KEYCODE_PAGE_UP ||
            keyCode == KeyEvent.KEYCODE_PAGE_DOWN
    }

    private fun isModifierKey(keyCode: Int): Boolean {
        return keyCode == KeyEvent.KEYCODE_SHIFT_LEFT ||
            keyCode == KeyEvent.KEYCODE_SHIFT_RIGHT ||
            keyCode == KeyEvent.KEYCODE_CTRL_LEFT ||
            keyCode == KeyEvent.KEYCODE_CTRL_RIGHT ||
            keyCode == KeyEvent.KEYCODE_ALT_LEFT ||
            keyCode == KeyEvent.KEYCODE_ALT_RIGHT ||
            keyCode == KeyEvent.KEYCODE_CAPS_LOCK ||
            keyCode == KeyEvent.KEYCODE_NUM_LOCK ||
            keyCode == KeyEvent.KEYCODE_SCROLL_LOCK
    }

    private fun extractChar(event: KeyEvent): Char? {
        val chars = event.characters
        if (!chars.isNullOrEmpty()) {
            return chars[0]
        }

        val keyCode = event.keyCode
        val isShift = event.isShiftPressed || (event.metaState and KeyEvent.META_SHIFT_ON != 0)

        // 1. Numpad keyCode mappings first (independent of NumLock / KeyCharacterMap)
        when (keyCode) {
            KeyEvent.KEYCODE_NUMPAD_0 -> return '0'
            KeyEvent.KEYCODE_NUMPAD_1 -> return '1'
            KeyEvent.KEYCODE_NUMPAD_2 -> return '2'
            KeyEvent.KEYCODE_NUMPAD_3 -> return '3'
            KeyEvent.KEYCODE_NUMPAD_4 -> return '4'
            KeyEvent.KEYCODE_NUMPAD_5 -> return '5'
            KeyEvent.KEYCODE_NUMPAD_6 -> return '6'
            KeyEvent.KEYCODE_NUMPAD_7 -> return '7'
            KeyEvent.KEYCODE_NUMPAD_8 -> return '8'
            KeyEvent.KEYCODE_NUMPAD_9 -> return '9'
            KeyEvent.KEYCODE_NUMPAD_DOT -> return '.'
            KeyEvent.KEYCODE_NUMPAD_DIVIDE -> return '/'
            KeyEvent.KEYCODE_NUMPAD_MULTIPLY -> return '*'
            KeyEvent.KEYCODE_NUMPAD_SUBTRACT -> return '-'
            KeyEvent.KEYCODE_NUMPAD_ADD -> return '+'
            KeyEvent.KEYCODE_NUMPAD_EQUALS -> return '='
        }

        // 2. Layout-independent Linux HID scanCode decoding (immune to KeyCharacterMap init delays & dead keys)
        if (event.scanCode != 0) {
            val table = if (isShift) US_SHIFTED else US_NORMAL
            table[event.scanCode]?.let { return it }
        }

        // 3. Direct Unicode fallback when scanCode == 0 or unmapped
        val effectiveMeta = event.metaState
        val uWithMeta = event.getUnicodeChar(effectiveMeta)
        if (uWithMeta in 32..126) {
            return uWithMeta.toChar()
        }

        if (!isShift) {
            val uNoMeta = event.getUnicodeChar(0)
            if (uNoMeta in 32..126) {
                return uNoMeta.toChar()
            }
        }

        val kcm = event.keyCharacterMap
        if (kcm != null) {
            val k1 = kcm.get(keyCode, effectiveMeta)
            if (k1 in 32..126) return k1.toChar()
            if (!isShift) {
                val k0 = kcm.get(keyCode, 0)
                if (k0 in 32..126) return k0.toChar()
            }
        }

        if (!isShift && keyCode in KeyEvent.KEYCODE_0..KeyEvent.KEYCODE_9) {
            return ('0'.code + (keyCode - KeyEvent.KEYCODE_0)).toChar()
        }

        if (keyCode in KeyEvent.KEYCODE_A..KeyEvent.KEYCODE_Z) {
            val baseChar = ('A'.code + (keyCode - KeyEvent.KEYCODE_A)).toChar()
            return if (isShift) baseChar else baseChar.lowercaseChar()
        }

        when (keyCode) {
            KeyEvent.KEYCODE_MINUS -> return if (isShift) '_' else '-'
            KeyEvent.KEYCODE_EQUALS -> return if (isShift) '+' else '='
            KeyEvent.KEYCODE_SEMICOLON -> return if (isShift) ':' else ';'
            KeyEvent.KEYCODE_SLASH -> return if (isShift) '?' else '/'
            KeyEvent.KEYCODE_BACKSLASH -> return if (isShift) '|' else '\\'
            KeyEvent.KEYCODE_COMMA -> return if (isShift) '<' else ','
            KeyEvent.KEYCODE_PERIOD -> return if (isShift) '>' else '.'
            KeyEvent.KEYCODE_SPACE -> return ' '
            KeyEvent.KEYCODE_GRAVE -> return if (isShift) '~' else '`'
            KeyEvent.KEYCODE_LEFT_BRACKET -> return if (isShift) '{' else '['
            KeyEvent.KEYCODE_RIGHT_BRACKET -> return if (isShift) '}' else ']'
            KeyEvent.KEYCODE_APOSTROPHE -> return if (isShift) '"' else '\''
            KeyEvent.KEYCODE_STAR -> return '*'
            KeyEvent.KEYCODE_POUND -> return '#'
            KeyEvent.KEYCODE_AT -> return '@'
            KeyEvent.KEYCODE_PLUS -> return '+'
            KeyEvent.KEYCODE_TAB -> return '\t'
        }

        return null
    }

    override fun onResume() {
        super.onResume()
        TallyBackgroundSyncService.isAppInForeground = true
        val pendingEvent = TallyBackgroundSyncService.consumePendingUpdateEvent()
        if (pendingEvent != null) {
            bgSyncChannel?.invokeMethod("onCacheUpdated", pendingEvent)
        }
    }

    override fun onPause() {
        super.onPause()
        TallyBackgroundSyncService.isAppInForeground = false
        if (isVolumePressed) {
            isVolumePressed = false
            volumeChannel?.invokeMethod("onVolumeKeyUp", null)
        }
    }

    override fun onDestroy() {
        TallyBackgroundSyncService.onCacheUpdatedCallback = null
        super.onDestroy()
    }
}
