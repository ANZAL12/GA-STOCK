package com.globalagencies.godown_scanner

import android.content.BroadcastReceiver
import android.content.Context
import android.content.Intent

/**
 * Restarts the lightweight Tally background sync service after device reboot
 * or app upgrade if the scanner tablet is already logged in.
 */
class BootCompletedReceiver : BroadcastReceiver() {
    override fun onReceive(context: Context, intent: Intent?) {
        val action = intent?.action ?: return
        if (action == Intent.ACTION_BOOT_COMPLETED || action == Intent.ACTION_MY_PACKAGE_REPLACED) {
            TallyBackgroundSyncService.startIfAuthenticated(context)
        }
    }
}
