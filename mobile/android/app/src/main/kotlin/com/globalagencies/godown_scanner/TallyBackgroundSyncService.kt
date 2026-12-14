package com.globalagencies.godown_scanner

import android.app.Notification
import android.app.NotificationChannel
import android.app.NotificationManager
import android.app.PendingIntent
import android.app.Service
import android.content.Context
import android.content.Intent
import android.content.pm.ServiceInfo
import android.media.RingtoneManager
import android.os.Build
import android.os.Handler
import android.os.IBinder
import android.os.Looper
import android.util.Log
import androidx.core.app.NotificationCompat
import okhttp3.MediaType.Companion.toMediaType
import okhttp3.OkHttpClient
import okhttp3.Request
import okhttp3.RequestBody.Companion.toRequestBody
import okhttp3.Response
import okhttp3.WebSocket
import okhttp3.WebSocketListener
import org.json.JSONArray
import org.json.JSONObject
import java.text.SimpleDateFormat
import java.util.Calendar
import java.util.Date
import java.util.Locale
import java.util.TimeZone
import java.util.concurrent.Executors
import java.util.concurrent.ScheduledFuture
import java.util.concurrent.TimeUnit

/**
 * Lightweight native Android Foreground Service that keeps a WebSocket connection
 * and gentle PostgreSQL-only sync active even when the Flutter UI is closed.
 *
 * Strictly NEVER calls /tally/sync or queries TallyPrime directly, so Tally PCs
 * experience zero extra load.
 */
class TallyBackgroundSyncService : Service() {

    companion object {
        private const val TAG = "TallyBgSync"
        private const val PREFS_NAME = "FlutterSharedPreferences"

        private const val CHANNEL_FOREGROUND_OLD = "ga_scanner_sync_channel"
        private const val CHANNEL_FOREGROUND = "ga_scanner_sync_bg_min"
        private const val CHANNEL_NEW_BILL = "ga_scanner_new_bill_channel"
        private const val NOTIF_ID_FOREGROUND = 4101
        private const val NOTIF_ID_BILL_BASE = 4200
        private const val PREF_ALERTED_KEYS = "bg_alerted_bill_keys"

        private const val DEFAULT_BASE_URL = "http://100.66.97.14:8000/api/v1"
        private const val PREF_BILL_ALERTS_ENABLED = "flutter.bill_alerts_enabled"

        @Volatile
        var isAppInForeground: Boolean = false

        @Volatile
        var pendingVouchersDirty: Boolean = false

        @Volatile
        var pendingSnapshotDirty: Boolean = false

        @Volatile
        var onCacheUpdatedCallback: ((String) -> Unit)? = null

        fun consumePendingUpdateEvent(): String? {
            if (pendingSnapshotDirty) {
                pendingSnapshotDirty = false
                pendingVouchersDirty = false
                return "snapshot_synced"
            }
            if (pendingVouchersDirty) {
                pendingVouchersDirty = false
                return "vouchers_synced"
            }
            return null
        }

        fun startIfAuthenticated(context: Context) {
            val prefs = context.getSharedPreferences(PREFS_NAME, Context.MODE_PRIVATE)
            val token = prefs.getString("flutter.access_token", null)
            if (token.isNullOrBlank()) return

            val intent = Intent(context, TallyBackgroundSyncService::class.java)
            try {
                if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.O) {
                    context.startForegroundService(intent)
                } else {
                    context.startService(intent)
                }
            } catch (e: Exception) {
                Log.w(TAG, "Failed to start foreground sync service: ${e.message}")
            }
        }

        fun stop(context: Context) {
            try {
                context.stopService(Intent(context, TallyBackgroundSyncService::class.java))
            } catch (e: Exception) {
                Log.w(TAG, "Failed to stop foreground sync service: ${e.message}")
            }
        }
    }

    private val mainHandler = Handler(Looper.getMainLooper())
    private val ioExecutor = Executors.newSingleThreadScheduledExecutor()
    private val cacheLock = Any()
    private val alertedBillKeys = HashSet<String>()
    private var hasSeededInitialAlertKeys = false

    private lateinit var httpClient: OkHttpClient
    private var webSocket: WebSocket? = null
    private var pingFuture: ScheduledFuture<*>? = null
    private var reconnectFuture: ScheduledFuture<*>? = null
    private var periodicFuture: ScheduledFuture<*>? = null
    private var snapshotDebounceFuture: ScheduledFuture<*>? = null

    @Volatile
    private var isStopped = false

    @Volatile
    private var wsConnected = false

    @Volatile
    private var reconnectAttempt = 0

    @Volatile
    private var lastVoucherSyncMs = 0L

    @Volatile
    private var lastSnapshotSyncMs = 0L

    @Volatile
    private var billNotifSeq = 0

    override fun onCreate() {
        super.onCreate()
        httpClient = OkHttpClient.Builder()
            .connectTimeout(10, TimeUnit.SECONDS)
            .readTimeout(20, TimeUnit.SECONDS)
            .writeTimeout(15, TimeUnit.SECONDS)
            .pingInterval(0, TimeUnit.SECONDS) // app-level "ping"/"pong" matching backend websocket.py
            .build()

        createNotificationChannels()
        // Call startForeground immediately onCreate before any SharedPreferences/JSON work
        // to avoid Android ForegroundServiceDidNotStartInTimeException / ANR on main thread.
        startForegroundNotification()
        ioExecutor.execute {
            if (isStopped) return@execute
            seedAlertedKeysFromCache()
            schedulePeriodicSafetySync()
            connectWebSocket()
        }
    }

    override fun onStartCommand(intent: Intent?, flags: Int, startId: Int): Int {
        startForegroundNotification()
        if (!isStopped && !ioExecutor.isShutdown) {
            ioExecutor.execute {
                if (isStopped) return@execute
                val prefs = getSharedPreferences(PREFS_NAME, Context.MODE_PRIVATE)
                val token = prefs.getString("flutter.access_token", null)
                if (token.isNullOrBlank()) {
                    stopSelf(startId)
                    return@execute
                }
                if (!wsConnected && webSocket == null) {
                    connectWebSocket()
                }
            }
        }
        return START_STICKY
    }

    override fun onDestroy() {
        isStopped = true
        pingFuture?.cancel(true)
        reconnectFuture?.cancel(true)
        periodicFuture?.cancel(true)
        snapshotDebounceFuture?.cancel(true)
        try {
            webSocket?.close(1000, "Service stopped")
        } catch (_: Exception) {}
        webSocket = null
        ioExecutor.shutdownNow()
        try {
            httpClient.dispatcher.executorService.shutdown()
            httpClient.connectionPool.evictAll()
        } catch (_: Exception) {}
        super.onDestroy()
    }

    override fun onBind(intent: Intent?): IBinder? = null

    private fun createNotificationChannels() {
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.O) {
            val nm = getSystemService(NotificationManager::class.java) ?: return
            // Remove legacy IMPORTANCE_LOW channel so Android does not show an intrusive banner/status popup
            try {
                nm.deleteNotificationChannel(CHANNEL_FOREGROUND_OLD)
            } catch (_: Exception) {}

            val fgChannel = NotificationChannel(
                CHANNEL_FOREGROUND,
                "Background Sync (Silent)",
                NotificationManager.IMPORTANCE_MIN
            ).apply {
                description = "Silent background connection for Tally updates"
                setShowBadge(false)
                setSound(null, null)
                enableVibration(false)
                enableLights(false)
                lockscreenVisibility = Notification.VISIBILITY_SECRET
            }
            nm.createNotificationChannel(fgChannel)

            val billChannel = NotificationChannel(
                CHANNEL_NEW_BILL,
                "New Tally Bills",
                NotificationManager.IMPORTANCE_HIGH
            ).apply {
                description = "Alerts when a new e-invoiced Tally sales bill arrives"
                enableVibration(true)
                vibrationPattern = longArrayOf(0L, 250L, 150L, 250L)
                enableLights(true)
                setShowBadge(true)
                lockscreenVisibility = Notification.VISIBILITY_PUBLIC
                setSound(
                    RingtoneManager.getDefaultUri(RingtoneManager.TYPE_NOTIFICATION),
                    Notification.AUDIO_ATTRIBUTES_DEFAULT
                )
            }
            nm.createNotificationChannel(billChannel)
        }
    }

    private fun startForegroundNotification() {
        val launchIntent = Intent(this, MainActivity::class.java).apply {
            flags = Intent.FLAG_ACTIVITY_NEW_TASK or Intent.FLAG_ACTIVITY_SINGLE_TOP
        }
        val piFlags = PendingIntent.FLAG_UPDATE_CURRENT or
            if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.M) PendingIntent.FLAG_IMMUTABLE else 0
        val pendingIntent = PendingIntent.getActivity(this, 0, launchIntent, piFlags)

        val notif = NotificationCompat.Builder(this, CHANNEL_FOREGROUND)
            .setSmallIcon(applicationInfo.icon)
            .setContentTitle("GA Scanner")
            .setContentText("Background sync active")
            .setOngoing(true)
            .setSilent(true)
            .setShowWhen(false)
            .setVisibility(NotificationCompat.VISIBILITY_SECRET)
            .setPriority(NotificationCompat.PRIORITY_MIN)
            .setForegroundServiceBehavior(NotificationCompat.FOREGROUND_SERVICE_DEFERRED)
            .setContentIntent(pendingIntent)
            .build()

        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.UPSIDE_DOWN_CAKE) {
            startForeground(NOTIF_ID_FOREGROUND, notif, ServiceInfo.FOREGROUND_SERVICE_TYPE_DATA_SYNC)
        } else if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.Q) {
            startForeground(NOTIF_ID_FOREGROUND, notif, ServiceInfo.FOREGROUND_SERVICE_TYPE_DATA_SYNC)
        } else {
            startForeground(NOTIF_ID_FOREGROUND, notif)
        }
    }

    private fun extractLedgerName(v: JSONObject): String {
        val ledger = v.optString("party_ledger_name", "").trim()
        if (ledger.isNotEmpty() && !ledger.equals("null", ignoreCase = true)) return ledger
        val party = v.optString("party_name", "").trim()
        if (party.isNotEmpty() && !party.equals("null", ignoreCase = true)) return party
        val buyer = v.optString("buyer_name", "").trim()
        if (buyer.isNotEmpty() && !buyer.equals("null", ignoreCase = true)) return buyer
        return "Customer"
    }

    private fun seedAlertedKeysFromCache() {
        synchronized(cacheLock) {
            val prefs = getSharedPreferences(PREFS_NAME, Context.MODE_PRIVATE)
            prefs.getStringSet(PREF_ALERTED_KEYS, null)?.let { saved ->
                alertedBillKeys.addAll(saved)
            }
            val raw = prefs.getString("flutter.cache_tally_vouchers_json", null)
            if (!raw.isNullOrBlank()) {
                try {
                    val arr = JSONArray(raw)
                    for (i in 0 until arr.length()) {
                        val item = arr.optJSONObject(i) ?: continue
                        val id = item.optString("id", "").trim().lowercase(Locale.ROOT)
                        val num = item.optString("voucher_number", "").trim().lowercase(Locale.ROOT)
                        if (id.isNotEmpty()) alertedBillKeys.add(id)
                        if (num.isNotEmpty()) alertedBillKeys.add(num)
                    }
                } catch (_: Exception) {}
            }
            hasSeededInitialAlertKeys = true
        }
    }

    private fun markBillAlerted(vararg keys: String) {
        synchronized(cacheLock) {
            var changed = false
            for (raw in keys) {
                val k = raw.trim().lowercase(Locale.ROOT)
                if (k.isNotEmpty() && alertedBillKeys.add(k)) {
                    changed = true
                }
            }
            if (changed) {
                val trimmed = if (alertedBillKeys.size > 300) {
                    alertedBillKeys.toList().takeLast(200).toHashSet()
                } else {
                    HashSet(alertedBillKeys)
                }
                val prefs = getSharedPreferences(PREFS_NAME, Context.MODE_PRIVATE)
                prefs.edit().putStringSet(PREF_ALERTED_KEYS, trimmed).apply()
            }
        }
    }

    private fun showNewBillNotification(
        voucherId: String,
        voucherNumber: String,
        ledgerName: String,
        totalQty: Double
    ) {
        if (isAppInForeground) return
        val prefs = getSharedPreferences(PREFS_NAME, Context.MODE_PRIVATE)
        if (!prefs.getBoolean(PREF_BILL_ALERTS_ENABLED, true)) return

        val dedupKey = (voucherId.ifBlank { voucherNumber }).trim().lowercase(Locale.ROOT)
        synchronized(cacheLock) {
            val idKey = voucherId.trim().lowercase(Locale.ROOT)
            val numKey = voucherNumber.trim().lowercase(Locale.ROOT)
            if ((idKey.isNotEmpty() && alertedBillKeys.contains(idKey)) ||
                (numKey.isNotEmpty() && alertedBillKeys.contains(numKey))) {
                return
            }
        }
        markBillAlerted(voucherId, voucherNumber)

        val nm = getSystemService(NotificationManager::class.java) ?: return

        val launchIntent = Intent(this, MainActivity::class.java).apply {
            flags = Intent.FLAG_ACTIVITY_NEW_TASK or Intent.FLAG_ACTIVITY_CLEAR_TOP
        }
        val piFlags = PendingIntent.FLAG_UPDATE_CURRENT or
            if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.M) PendingIntent.FLAG_IMMUTABLE else 0
        val pendingIntent = PendingIntent.getActivity(this, 1, launchIntent, piFlags)

        val qtyLabel = if (totalQty % 1.0 == 0.0) totalQty.toInt().toString() else totalQty.toString()
        val unitWord = if (qtyLabel == "1") "unit" else "units"
        val body = if (totalQty > 0) "Bill $voucherNumber • $qtyLabel $unitWord" else "Bill $voucherNumber"

        val notif = NotificationCompat.Builder(this, CHANNEL_NEW_BILL)
            .setSmallIcon(applicationInfo.icon)
            .setContentTitle(ledgerName)
            .setContentText(body)
            .setSubText("New Tally Bill")
            .setStyle(NotificationCompat.BigTextStyle().bigText(body))
            .setCategory(NotificationCompat.CATEGORY_MESSAGE)
            .setVisibility(NotificationCompat.VISIBILITY_PUBLIC)
            .setVibrate(longArrayOf(0L, 250L, 150L, 250L))
            .setAutoCancel(true)
            .setPriority(NotificationCompat.PRIORITY_HIGH)
            .setDefaults(NotificationCompat.DEFAULT_ALL)
            .setContentIntent(pendingIntent)
            .build()

        val notifId = if (dedupKey.isNotEmpty()) {
            NOTIF_ID_BILL_BASE + (dedupKey.hashCode() and 0x0FFF)
        } else {
            billNotifSeq = (billNotifSeq + 1) % 20
            NOTIF_ID_BILL_BASE + billNotifSeq
        }
        nm.notify(notifId, notif)
    }

    private fun getBaseUrl(): String {
        val prefs = getSharedPreferences(PREFS_NAME, Context.MODE_PRIVATE)
        val raw = prefs.getString("flutter.base_url", null)?.trim()
        return if (raw.isNullOrEmpty()) DEFAULT_BASE_URL else raw.trimEnd('/')
    }

    private fun getWsUrl(): String {
        var ws = getBaseUrl()
            .replaceFirst("https://", "wss://")
            .replaceFirst("http://", "ws://")
        if (!ws.endsWith("/ws")) {
            ws = "$ws/ws"
        }
        return ws
    }

    private fun connectWebSocket() {
        if (isStopped) return
        val prefs = getSharedPreferences(PREFS_NAME, Context.MODE_PRIVATE)
        val token = prefs.getString("flutter.access_token", null)
        if (token.isNullOrBlank()) {
            stopSelf()
            return
        }

        val wsUrl = getWsUrl()
        val req = Request.Builder().url(wsUrl).build()

        try {
            webSocket?.cancel()
        } catch (_: Exception) {}

        webSocket = httpClient.newWebSocket(req, object : WebSocketListener() {
            override fun onOpen(webSocket: WebSocket, response: Response) {
                Log.d(TAG, "Background WebSocket connected: $wsUrl")
                wsConnected = true
                reconnectAttempt = 0
                startPingLoop(webSocket)
                // Only sync missed bills if cache wasn't just synced
                val now = System.currentTimeMillis()
                if (now - lastVoucherSyncMs >= 15_000L) {
                    ioExecutor.execute { syncVouchersFromBackend() }
                }
            }

            override fun onMessage(webSocket: WebSocket, text: String) {
                if (text == "pong") return
                ioExecutor.execute { handleWebSocketPayload(text) }
            }

            override fun onClosing(webSocket: WebSocket, code: Int, reason: String) {
                webSocket.close(1000, null)
            }

            override fun onClosed(webSocket: WebSocket, code: Int, reason: String) {
                wsConnected = false
                this@TallyBackgroundSyncService.webSocket = null
                pingFuture?.cancel(true)
                scheduleReconnect()
            }

            override fun onFailure(webSocket: WebSocket, t: Throwable, response: Response?) {
                Log.d(TAG, "Background WebSocket disconnected: ${t.message}")
                wsConnected = false
                this@TallyBackgroundSyncService.webSocket = null
                pingFuture?.cancel(true)
                scheduleReconnect()
            }
        })
    }

    private fun startPingLoop(ws: WebSocket) {
        pingFuture?.cancel(true)
        pingFuture = ioExecutor.scheduleAtFixedRate({
            if (!isStopped && wsConnected) {
                try {
                    ws.send("ping")
                } catch (_: Exception) {}
            }
        }, 25, 25, TimeUnit.SECONDS)
    }

    private fun scheduleReconnect() {
        if (isStopped) return
        reconnectFuture?.cancel(false)
        val delaysSec = longArrayOf(3, 6, 15, 30)
        val delay = delaysSec[reconnectAttempt.coerceAtMost(delaysSec.size - 1)]
        reconnectAttempt++
        reconnectFuture = ioExecutor.schedule({
            if (!isStopped && !wsConnected) {
                connectWebSocket()
            }
        }, delay, TimeUnit.SECONDS)
    }

    private fun schedulePeriodicSafetySync() {
        periodicFuture?.cancel(true)
        periodicFuture = ioExecutor.scheduleAtFixedRate({
            if (isStopped) return@scheduleAtFixedRate
            // When app is actively in foreground with live WS, Flutter handles sync directly
            if (isAppInForeground && wsConnected) return@scheduleAtFixedRate
            val now = System.currentTimeMillis()
            // Gentle PostgreSQL-only safety check: every 5m if WS alive, 60s if WS down
            val minIntervalMs = if (wsConnected) 300_000L else 60_000L
            if (now - lastVoucherSyncMs >= minIntervalMs) {
                syncVouchersFromBackend()
            }
        }, 60, 60, TimeUnit.SECONDS)
    }

    private fun handleWebSocketPayload(rawJson: String) {
        try {
            // While Flutter UI is active in foreground, Dart's WebSocketService + OfflineManager
            // already process all WS events in RAM without needing redundant disk commits/reloads.
            if (isAppInForeground) return

            val obj = JSONObject(rawJson)
            val event = obj.optString("event", obj.optString("type", ""))
            val data = obj.optJSONObject("data") ?: return

            when (event) {
                "tally_bill_created" -> {
                    val isProc = data.optBoolean("is_processed", false)
                    val isCanc = data.optBoolean("is_cancelled", false)
                    val isDel = data.optBoolean("is_deleted", false)
                    if (!isProc && !isCanc && !isDel) {
                        upsertVoucherIntoCache(data)
                        val vId = data.optString("id", "")
                        val vNo = data.optString("voucher_number", "Bill")
                        val ledger = extractLedgerName(data)
                        val qty = data.optDouble("total_quantity", 0.0)
                        showNewBillNotification(vId, vNo, ledger, qty)
                        notifyFlutterUi("tally_bill_created")
                    }
                }
                "tally_bill_processed", "tally_bill_cancelled", "bill_cancelled" -> {
                    val bId = data.optString("id", "").trim().lowercase(Locale.ROOT)
                    val bNum = data.optString("voucher_number", data.optString("bill_number", ""))
                        .trim()
                        .lowercase(Locale.ROOT)
                    removeVoucherFromCache(bId, bNum)
                    notifyFlutterUi(event)
                }
                "product_created", "product_updated", "product_deleted",
                "shop_created", "shop_updated", "shop_deleted",
                "stock_updated" -> {
                    scheduleDebouncedSnapshotSync()
                }
            }
        } catch (e: Exception) {
            Log.d(TAG, "Error handling WS message: ${e.message}")
        }
    }

    private fun scheduleDebouncedSnapshotSync() {
        snapshotDebounceFuture?.cancel(false)
        snapshotDebounceFuture = ioExecutor.schedule({
            val now = System.currentTimeMillis()
            if (!isStopped && now - lastSnapshotSyncMs >= 10_000L) {
                syncSnapshotFromBackend()
            }
        }, 3, TimeUnit.SECONDS)
    }

    private fun todayYmd(): String =
        SimpleDateFormat("yyyy-MM-dd", Locale.US).format(Date())

    private fun daysAgoYmd(days: Int): String {
        val cal = Calendar.getInstance()
        cal.add(Calendar.DAY_OF_YEAR, -days)
        return SimpleDateFormat("yyyy-MM-dd", Locale.US).format(cal.time)
    }

    private fun isWithinDateRangeOrSynced(v: JSONObject, fromStr: String, toStr: String): Boolean {
        val vDate = v.optString("voucher_date", "").trim()
        if (vDate.length >= 10) {
            val ymd = vDate.substring(0, 10)
            if (ymd >= fromStr && ymd <= toStr) return true
        }

        val cRaw = v.optString("created_at", "").trim()
        if (cRaw.isNotEmpty()) {
            val localDate = parseIsoToLocalYmd(cRaw)
            if (localDate != null && localDate >= fromStr && localDate <= toStr) return true
        }
        return vDate.isEmpty() && cRaw.isEmpty()
    }

    private fun parseIsoToLocalYmd(raw: String): String? {
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.O) {
            try {
                val odt = java.time.OffsetDateTime.parse(raw)
                return odt.atZoneSameInstant(java.time.ZoneId.systemDefault())
                    .toLocalDate()
                    .toString()
            } catch (_: Exception) {}
            try {
                val ldt = java.time.LocalDateTime.parse(raw)
                return ldt.toLocalDate().toString()
            } catch (_: Exception) {}
        }
        val normalized = raw.replace(Regex("\\.\\d+"), "")
        val formats = arrayOf(
            "yyyy-MM-dd'T'HH:mm:ss'Z'",
            "yyyy-MM-dd'T'HH:mm:ssXXX",
            "yyyy-MM-dd'T'HH:mm:ss"
        )
        for (fmt in formats) {
            try {
                val parser = SimpleDateFormat(fmt, Locale.US)
                if (fmt.endsWith("'Z'")) {
                    parser.timeZone = TimeZone.getTimeZone("UTC")
                }
                val dt = parser.parse(normalized) ?: continue
                return SimpleDateFormat("yyyy-MM-dd", Locale.US).format(dt)
            } catch (_: Exception) {}
        }
        return if (raw.length >= 10) raw.substring(0, 10) else null
    }

    private fun loadProcessedKeysLocked(): Set<String> {
        val prefs = getSharedPreferences(PREFS_NAME, Context.MODE_PRIVATE)
        val raw = prefs.getString("flutter.cache_tally_processed_keys_json", null) ?: return emptySet()
        return try {
            val arr = JSONArray(raw)
            buildSet {
                for (i in 0 until arr.length()) {
                    val item = arr.optString(i, "").trim().lowercase(Locale.ROOT)
                    if (item.isNotEmpty()) add(item)
                }
            }
        } catch (_: Exception) {
            emptySet()
        }
    }

    private fun upsertVoucherIntoCache(voucher: JSONObject) {
        synchronized(cacheLock) {
            val prefs = getSharedPreferences(PREFS_NAME, Context.MODE_PRIVATE)
            val processedKeys = loadProcessedKeysLocked()
            val vId = voucher.optString("id", "").trim().lowercase(Locale.ROOT)
            val vNum = voucher.optString("voucher_number", "").trim().lowercase(Locale.ROOT)
            if ((vId.isNotEmpty() && processedKeys.contains(vId)) ||
                (vNum.isNotEmpty() && processedKeys.contains(vNum))) {
                return
            }

            val existingRaw = prefs.getString("flutter.cache_tally_vouchers_json", null)
            val result = JSONArray()
            result.put(voucher)

            if (!existingRaw.isNullOrBlank()) {
                try {
                    val arr = JSONArray(existingRaw)
                    for (i in 0 until arr.length()) {
                        val item = arr.optJSONObject(i) ?: continue
                        val id = item.optString("id", "").trim().lowercase(Locale.ROOT)
                        val num = item.optString("voucher_number", "").trim().lowercase(Locale.ROOT)
                        if (id != vId && num != vNum) {
                            result.put(item)
                        }
                    }
                } catch (_: Exception) {}
            }

            prefs.edit().putString("flutter.cache_tally_vouchers_json", result.toString()).commit()
            pendingVouchersDirty = true
        }
    }

    private fun removeVoucherFromCache(targetId: String, targetNum: String) {
        synchronized(cacheLock) {
            val prefs = getSharedPreferences(PREFS_NAME, Context.MODE_PRIVATE)
            val existingRaw = prefs.getString("flutter.cache_tally_vouchers_json", null) ?: return
            try {
                val arr = JSONArray(existingRaw)
                val updated = JSONArray()
                for (i in 0 until arr.length()) {
                    val item = arr.optJSONObject(i) ?: continue
                    val id = item.optString("id", "").trim().lowercase(Locale.ROOT)
                    val num = item.optString("voucher_number", "").trim().lowercase(Locale.ROOT)
                    if ((targetId.isNotEmpty() && id == targetId) ||
                        (targetNum.isNotEmpty() && num == targetNum)) {
                        continue
                    }
                    updated.put(item)
                }
                prefs.edit().putString("flutter.cache_tally_vouchers_json", updated.toString()).commit()
                pendingVouchersDirty = true
            } catch (_: Exception) {}
        }
    }

    private fun executeAuthenticatedGet(url: String): String? {
        val prefs = getSharedPreferences(PREFS_NAME, Context.MODE_PRIVATE)
        var token = prefs.getString("flutter.access_token", null)
        if (token.isNullOrBlank()) {
            stopSelf()
            return null
        }
        val deviceUid = prefs.getString("flutter.device_uid", null)

        fun runReq(authToken: String): Response {
            val rb = Request.Builder()
                .url(url)
                .get()
                .addHeader("Content-Type", "application/json")
                .addHeader("Authorization", "Bearer $authToken")
            if (!deviceUid.isNullOrBlank()) {
                rb.addHeader("X-Device-Uid", deviceUid)
                rb.addHeader("X-Device-Id", deviceUid)
            }
            return httpClient.newCall(rb.build()).execute()
        }

        try {
            runReq(token).use { res ->
                if (res.code == 200) {
                    return res.body?.string()
                }
                if (res.code == 403) {
                    prefs.edit()
                        .remove("flutter.access_token")
                        .remove("flutter.refresh_token")
                        .putBoolean("flutter.device_approved", false)
                        .commit()
                    stopSelf()
                    return null
                }
                if (res.code == 401) {
                    val refreshed = refreshAccessToken()
                    if (refreshed != null) {
                        token = refreshed
                    } else {
                        return null
                    }
                } else {
                    return null
                }
            }
            runReq(token!!).use { retryRes ->
                if (retryRes.code == 200) {
                    return retryRes.body?.string()
                }
                if (retryRes.code == 403) {
                    prefs.edit()
                        .remove("flutter.access_token")
                        .remove("flutter.refresh_token")
                        .putBoolean("flutter.device_approved", false)
                        .commit()
                    stopSelf()
                }
            }
        } catch (e: Exception) {
            Log.d(TAG, "GET $url failed: ${e.message}")
        }
        return null
    }

    private fun refreshAccessToken(): String? {
        val prefs = getSharedPreferences(PREFS_NAME, Context.MODE_PRIVATE)
        val refreshToken = prefs.getString("flutter.refresh_token", null) ?: return null
        val deviceUid = prefs.getString("flutter.device_uid", null)
        val url = "${getBaseUrl()}/auth/refresh"
        val body = JSONObject().put("refresh_token", refreshToken)
            .toString()
            .toRequestBody("application/json; charset=utf-8".toMediaType())

        try {
            val rb = Request.Builder().url(url).post(body)
            if (!deviceUid.isNullOrBlank()) {
                rb.addHeader("X-Device-Uid", deviceUid)
                rb.addHeader("X-Device-Id", deviceUid)
            }
            httpClient.newCall(rb.build()).execute().use { res ->
                if (res.code == 200) {
                    val json = JSONObject(res.body?.string() ?: return null)
                    val newToken = json.optString("access_token", "")
                    if (newToken.isNotEmpty()) {
                        prefs.edit().putString("flutter.access_token", newToken).commit()
                        return newToken
                    }
                } else if (res.code == 401 || res.code == 403) {
                    prefs.edit()
                        .remove("flutter.access_token")
                        .remove("flutter.refresh_token")
                        .apply()
                    if (res.code == 403) {
                        prefs.edit().putBoolean("flutter.device_approved", false).commit()
                    }
                    stopSelf()
                }
            }
        } catch (e: Exception) {
            Log.d(TAG, "Token refresh failed: ${e.message}")
        }
        return null
    }

    private fun syncVouchersFromBackend() {
        val today = todayYmd()
        val fromDate = daysAgoYmd(10)
        val url = "${getBaseUrl()}/tally/sales-vouchers" +
            "?limit=150&offset=0&from_date=$fromDate&to_date=$today" +
            "&is_processed=false&is_cancelled=false&include_synced_in_range=true"

        val body = executeAuthenticatedGet(url) ?: return
        lastVoucherSyncMs = System.currentTimeMillis()

        try {
            val arr = JSONArray(body)
            val filtered = JSONArray()
            val newlyDiscovered = ArrayList<JSONObject>()
            synchronized(cacheLock) {
                val prefs = getSharedPreferences(PREFS_NAME, Context.MODE_PRIVATE)
                val previousKeys = HashSet<String>()
                val prevRaw = prefs.getString("flutter.cache_tally_vouchers_json", null)
                if (!prevRaw.isNullOrBlank()) {
                    try {
                        val prevArr = JSONArray(prevRaw)
                        for (i in 0 until prevArr.length()) {
                            val item = prevArr.optJSONObject(i) ?: continue
                            val id = item.optString("id", "").trim().lowercase(Locale.ROOT)
                            val num = item.optString("voucher_number", "").trim().lowercase(Locale.ROOT)
                            if (id.isNotEmpty()) previousKeys.add(id)
                            if (num.isNotEmpty()) previousKeys.add(num)
                        }
                    } catch (_: Exception) {}
                }

                val processedKeys = loadProcessedKeysLocked()
                for (i in 0 until arr.length()) {
                    val v = arr.optJSONObject(i) ?: continue
                    if (v.optBoolean("is_processed", false) ||
                        v.optBoolean("is_cancelled", false) ||
                        v.optBoolean("is_deleted", false)) {
                        continue
                    }
                    val vId = v.optString("id", "").trim().lowercase(Locale.ROOT)
                    val vNum = v.optString("voucher_number", "").trim().lowercase(Locale.ROOT)
                    if ((vId.isNotEmpty() && processedKeys.contains(vId)) ||
                        (vNum.isNotEmpty() && processedKeys.contains(vNum))) {
                        continue
                    }
                    if (!isWithinDateRangeOrSynced(v, fromDate, today)) continue
                    filtered.put(v)

                    val key = vId.ifEmpty { vNum }
                    if (!hasSeededInitialAlertKeys) {
                        markBillAlerted(vId, vNum)
                    } else if (key.isNotEmpty() &&
                        !previousKeys.contains(vId) &&
                        !previousKeys.contains(vNum) &&
                        !alertedBillKeys.contains(vId) &&
                        !alertedBillKeys.contains(vNum)) {
                        newlyDiscovered.add(v)
                    }
                }
                hasSeededInitialAlertKeys = true

                prefs.edit().putString("flutter.cache_tally_vouchers_json", filtered.toString()).commit()
                pendingVouchersDirty = true
            }
            for (nv in newlyDiscovered) {
                showNewBillNotification(
                    nv.optString("id", ""),
                    nv.optString("voucher_number", "Bill"),
                    extractLedgerName(nv),
                    nv.optDouble("total_quantity", 0.0)
                )
            }
            notifyFlutterUi("vouchers_synced")
        } catch (e: Exception) {
            Log.d(TAG, "Failed parsing sales-vouchers response: ${e.message}")
        }
    }

    private fun syncSnapshotFromBackend() {
        val url = "${getBaseUrl()}/sync/snapshot"
        val body = executeAuthenticatedGet(url) ?: return
        lastSnapshotSyncMs = System.currentTimeMillis()

        try {
            val data = JSONObject(body)
            synchronized(cacheLock) {
                val prefs = getSharedPreferences(PREFS_NAME, Context.MODE_PRIVATE)
                val editor = prefs.edit()
                data.optJSONArray("products")?.let {
                    editor.putString("flutter.cache_products_json", it.toString())
                }
                data.optJSONArray("categories")?.let {
                    editor.putString("flutter.cache_categories_json", it.toString())
                }
                data.optJSONArray("shops")?.let {
                    editor.putString("flutter.cache_shops_json", it.toString())
                }
                data.optJSONObject("serials")?.let {
                    val upperMap = JSONObject()
                    val keys = it.keys()
                    while (keys.hasNext()) {
                        val k = keys.next()
                        upperMap.put(k.uppercase(Locale.ROOT), it.get(k))
                    }
                    editor.putString("flutter.cache_serials_snapshot_json", upperMap.toString())
                }
                editor.commit()
                pendingSnapshotDirty = true
            }
            notifyFlutterUi("snapshot_synced")
        } catch (e: Exception) {
            Log.d(TAG, "Failed parsing snapshot response: ${e.message}")
        }
    }

    private fun notifyFlutterUi(eventType: String) {
        if (isStopped || !isAppInForeground) return
        val cb = onCacheUpdatedCallback ?: return
        mainHandler.post {
            if (!isStopped && isAppInForeground) {
                try {
                    cb.invoke(eventType)
                } catch (_: Exception) {}
            }
        }
    }
}
