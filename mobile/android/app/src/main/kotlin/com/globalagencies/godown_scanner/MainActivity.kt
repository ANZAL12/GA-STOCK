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
import android.provider.Settings
import android.view.KeyCharacterMap
import android.view.KeyEvent
import android.view.WindowManager
import androidx.core.app.ActivityCompat
import androidx.core.app.NotificationManagerCompat
import androidx.core.content.ContextCompat
import io.flutter.embedding.android.FlutterActivity
import io.flutter.embedding.engine.FlutterEngine
import io.flutter.plugin.common.MethodChannel

class MainActivity : FlutterActivity() {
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
    private var lastKeystrokeTime: Long = 0L
    private var lastBurstEndTime: Long = 0L
    private var hasTerminatorInBurst = false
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

        // 2. Hardware scanner channel (native zero-latency interceptor)
        scannerChannel = MethodChannel(flutterEngine.dartExecutor.binaryMessenger, SCANNER_CHANNEL)
        scannerChannel?.setMethodCallHandler { call, result ->
            when (call.method) {
                "setEnabled" -> {
                    isScannerEnabled = call.argument<Boolean>("enabled") ?: true
                    result.success(true)
                }
                "clearBuffer" -> {
                    clearScannerBuffer()
                    currentFocus?.let { view ->
                        val imm = getSystemService(android.content.Context.INPUT_METHOD_SERVICE) as? android.view.inputmethod.InputMethodManager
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
        lastKeystrokeTime = 0L
        hasTerminatorInBurst = false
        if (hadData) {
            notifyScanReceiving(false, 0)
        }
    }

    private fun finalizeScannerBurst() {
        burstRunnable?.let { mainHandler.removeCallbacks(it) }
        burstRunnable = null
        lastKeystrokeTime = 0L
        lastBurstEndTime = System.currentTimeMillis()
        val terminated = hasTerminatorInBurst
        hasTerminatorInBurst = false

        val raw = scannerBuffer.toString()
        scannerBuffer.setLength(0)
        notifyScanReceiving(false, 0)

        if (raw.isBlank()) return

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

    private fun determineQuietWindow(): Long {
        // Wait-state quiet windows (only used if the scanner hasn't sent Enter yet):
        // Hold generously so Bluetooth / 2.4GHz RF retransmission pauses never cut off characters.
        // Scanners that send Enter finalize cleanly after a 140ms trailing-packet settle wait.
        if (hasTerminatorInBurst) {
            return 140L
        }
        val cold = lastBurstEndTime == 0L || (System.currentTimeMillis() - lastBurstEndTime > 5000L)
        return when {
            cold || scannerBuffer.length < 6 -> 2400L
            else -> 1100L
        }
    }

    override fun dispatchKeyEvent(event: KeyEvent): Boolean {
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
            return super.dispatchKeyEvent(event)
        }

        val keyCode = event.keyCode

        // Allow volume keys to adjust volume when not in volume trigger mode
        if (keyCode == KeyEvent.KEYCODE_VOLUME_UP || keyCode == KeyEvent.KEYCODE_VOLUME_DOWN) {
            return super.dispatchKeyEvent(event)
        }

        // Never intercept on-screen soft keyboard events or editing/navigation keys (e.g. Backspace)
        val isVirtualSoftKey = (event.flags and KeyEvent.FLAG_SOFT_KEYBOARD) != 0 ||
            event.deviceId == KeyCharacterMap.VIRTUAL_KEYBOARD
        if (isVirtualSoftKey || isEditingOrNavKey(keyCode)) {
            return super.dispatchKeyEvent(event)
        }

        // Consume UP events for scanner keys so trailing events never reach UI
        if (event.action == KeyEvent.ACTION_UP) {
            if (isPotentialScannerKey(event)) {
                return true
            }
            return super.dispatchKeyEvent(event)
        }

        // Handle ACTION_MULTIPLE (sent by some USB wedges or Android barcode drivers)
        if (event.action == KeyEvent.ACTION_MULTIPLE) {
            val characters = event.characters
            if (!characters.isNullOrEmpty()) {
                val now = System.currentTimeMillis()
                if (lastKeystrokeTime != 0L && now - lastKeystrokeTime > 4000) {
                    scannerBuffer.setLength(0)
                    hasTerminatorInBurst = false
                }
                lastKeystrokeTime = now
                scannerBuffer.append(characters)
                if (characters.contains('\n') || characters.contains('\r')) {
                    hasTerminatorInBurst = true
                }
                notifyScanReceiving(true, scannerBuffer.length)
                scheduleBurstCompletion(determineQuietWindow())
                return true
            }
        }

        if (event.action != KeyEvent.ACTION_DOWN) {
            return super.dispatchKeyEvent(event)
        }

        // Ignore Android key-repeat events (delayed HID ACTION_UP would otherwise duplicate chars)
        if (event.repeatCount > 0) {
            return true
        }

        // Hide soft keyboard once at the start of a burst without clearing FlutterView focus
        // (clearing FlutterView focus mid-burst resets Android InputConnection on the first scan)
        if (scannerBuffer.isEmpty() && isPotentialScannerKey(event)) {
            currentFocus?.let { view ->
                val imm = getSystemService(android.content.Context.INPUT_METHOD_SERVICE) as? android.view.inputmethod.InputMethodManager
                imm?.hideSoftInputFromWindow(view.windowToken, 0)
            }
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

        val now = System.currentTimeMillis()
        if (lastKeystrokeTime != 0L && now - lastKeystrokeTime > 4000) {
            scannerBuffer.setLength(0)
            hasTerminatorInBurst = false
        }

        // Check for Terminator Keys (Enter / Numpad Enter / \n / \r)
        val isTerminator = (keyCode == KeyEvent.KEYCODE_ENTER ||
                keyCode == KeyEvent.KEYCODE_NUMPAD_ENTER ||
                event.unicodeChar == '\n'.code ||
                event.unicodeChar == '\r'.code)

        if (isTerminator) {
            lastKeystrokeTime = now
            hasTerminatorInBurst = true
            scannerBuffer.append('\n')
            notifyScanReceiving(true, scannerBuffer.length)
            // Wait 140ms settle window in case trailing HID packets or CR/LF arrive slightly behind
            scheduleBurstCompletion(140L)
            return true
        }

        // Handle multi-char string if provided on ACTION_DOWN, otherwise single character extraction
        val rawChars = event.characters
        if (!rawChars.isNullOrEmpty()) {
            lastKeystrokeTime = now
            scannerBuffer.append(rawChars)
            if (rawChars.contains('\n') || rawChars.contains('\r')) {
                hasTerminatorInBurst = true
            }
            notifyScanReceiving(true, scannerBuffer.length)
            scheduleBurstCompletion(determineQuietWindow())
            return true
        }

        // Extract single character
        val char = extractChar(event)
        if (char != null) {
            lastKeystrokeTime = now
            scannerBuffer.append(char)
            notifyScanReceiving(true, scannerBuffer.length)
            scheduleBurstCompletion(determineQuietWindow())
            return true
        }

        // If it's a potential scanner key that couldn't be mapped to printable ASCII,
        // still swallow it so raw unprintable characters never leak into UI fields during a burst!
        if (isPotentialScannerKey(event)) {
            return true
        }

        return super.dispatchKeyEvent(event)
    }

    private fun isPotentialScannerKey(event: KeyEvent): Boolean {
        val keyCode = event.keyCode
        if (keyCode == KeyEvent.KEYCODE_ENTER || keyCode == KeyEvent.KEYCODE_NUMPAD_ENTER || keyCode == KeyEvent.KEYCODE_TAB) return true
        if (keyCode in KeyEvent.KEYCODE_0..KeyEvent.KEYCODE_9) return true
        if (keyCode in KeyEvent.KEYCODE_A..KeyEvent.KEYCODE_Z) return true
        if (keyCode in KeyEvent.KEYCODE_NUMPAD_0..KeyEvent.KEYCODE_NUMPAD_9) return true
        if (isModifierKey(keyCode)) return true
        if (event.isPrintingKey) return true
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

        // 1. Numpad mappings (very common on 2.4G wireless scanners & OTG wedges)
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

        val isShift = event.isShiftPressed || (event.metaState and KeyEvent.META_SHIFT_ON != 0)
        val effectiveMeta = event.metaState

        // 2. Direct Unicode with effective metaState (Shift, Alt, etc.)
        val uWithMeta = event.getUnicodeChar(effectiveMeta)
        if (uWithMeta in 32..126) {
            return uWithMeta.toChar()
        }

        // 3. Direct Unicode without metaState (only when Shift is not active)
        if (!isShift) {
            val uNoMeta = event.getUnicodeChar(0)
            if (uNoMeta in 32..126) {
                return uNoMeta.toChar()
            }
        }

        // 4. KeyCharacterMap explicit lookup (with safety against primitive 0)
        val kcm = event.keyCharacterMap
        if (kcm != null) {
            val k1 = kcm.get(keyCode, effectiveMeta)
            if (k1 in 32..126) return k1.toChar()
            if (!isShift) {
                val k0 = kcm.get(keyCode, 0)
                if (k0 in 32..126) return k0.toChar()
            }
        }

        // 5. Physical key code fallback for standard top-row digits 0-9 (only when Shift is not active)
        if (!isShift && keyCode in KeyEvent.KEYCODE_0..KeyEvent.KEYCODE_9) {
            return ('0'.code + (keyCode - KeyEvent.KEYCODE_0)).toChar()
        }

        // 6. Physical key code fallback for standard letters A-Z
        if (keyCode in KeyEvent.KEYCODE_A..KeyEvent.KEYCODE_Z) {
            val baseChar = ('A'.code + (keyCode - KeyEvent.KEYCODE_A)).toChar()
            return if (isShift) baseChar else baseChar.lowercaseChar()
        }

        // 7. Comprehensive symbol mappings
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
