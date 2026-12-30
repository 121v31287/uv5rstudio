package com.uv5rstudio.rt950monitor

import android.Manifest
import android.annotation.SuppressLint
import android.bluetooth.*
import android.bluetooth.le.ScanCallback
import android.bluetooth.le.ScanFilter
import android.bluetooth.le.ScanResult
import android.bluetooth.le.ScanSettings
import android.content.Context
import android.content.pm.PackageManager
import android.graphics.Color
import android.graphics.Typeface
import android.os.*
import android.view.Gravity
import android.view.ViewGroup
import android.widget.*
import androidx.activity.result.contract.ActivityResultContracts
import androidx.appcompat.app.AppCompatActivity
import androidx.core.content.ContextCompat
import java.io.ByteArrayOutputStream
import java.security.SecureRandom
import java.text.SimpleDateFormat
import java.util.*

class MainActivity : AppCompatActivity() {

    companion object {
        val SVC_FFE0: UUID = UUID.fromString("0000ffe0-0000-1000-8000-00805f9b34fb")
        val CHR_FFE1: UUID = UUID.fromString("0000ffe1-0000-1000-8000-00805f9b34fb")
        val CHR_FF31: UUID = UUID.fromString("0000ff31-0000-1000-8000-00805f9b34fb")
        val CCCD_UUID: UUID = UUID.fromString("00002902-0000-1000-8000-00805f9b34fb")
    }

    private lateinit var statusPill: TextView
    private lateinit var subText: TextView
    private lateinit var connectBtn: Button
    private lateinit var pollBtn: Button
    private lateinit var modeBtn: Button
    private lateinit var feedLayout: LinearLayout
    private lateinit var acarsCountTv: TextView
    private lateinit var aprsCountTv: TextView
    private lateinit var frameCountTv: TextView

    private var btAdapter: BluetoothAdapter? = null
    private var gatt: BluetoothGatt? = null
    private var dataChar: BluetoothGattCharacteristic? = null
    private var unlockChar: BluetoothGattCharacteristic? = null
    private var isScanning = false
    private var isConnected = false
    private var showAllText = false
    private var txSeq = 1

    private val handler = Handler(Looper.getMainLooper())
    private val writeQueue: ArrayDeque<ByteArray> = ArrayDeque()
    private var writingNow = false
    private val rxFrameBuf = ByteArrayOutputStream()

    private var acarsCount = 0
    private var aprsCount = 0
    private var frameCount = 0
    private val seenStrings = LinkedHashSet<String>()

    private val permLauncher = registerForActivityResult(
        ActivityResultContracts.RequestMultiplePermissions()
    ) { grants ->
        if (grants.values.all { it }) {
            startBleScan()
        } else {
            subText.text = "Bluetooth permissions are required to find 'walkie-talkie'."
        }
    }

    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        window.statusBarColor = Color.parseColor("#070B12")
        buildUi()

        val mgr = getSystemService(Context.BLUETOOTH_SERVICE) as BluetoothManager
        btAdapter = mgr.adapter
    }

    private fun buildUi() {
        val root = LinearLayout(this).apply {
            orientation = LinearLayout.VERTICAL
            setBackgroundColor(Color.parseColor("#070B12"))
            setPadding(32, 48, 32, 24)
        }

        val header = LinearLayout(this).apply {
            orientation = LinearLayout.VERTICAL
            setBackgroundColor(Color.parseColor("#0F1724"))
            setPadding(32, 28, 32, 28)
        }

        val topRow = LinearLayout(this).apply {
            orientation = LinearLayout.HORIZONTAL
            gravity = Gravity.CENTER_VERTICAL
        }

        val title = TextView(this).apply {
            text = "RT-950 PRO // ACARS & APRS"
            setTextColor(Color.parseColor("#00E5FF"))
            textSize = 18f
            setTypeface(null, Typeface.BOLD)
            layoutParams = LinearLayout.LayoutParams(0, ViewGroup.LayoutParams.WRAP_CONTENT, 1f)
        }

        statusPill = TextView(this).apply {
            text = "OFFLINE"
            setTextColor(Color.parseColor("#FFD54F"))
            setBackgroundColor(Color.parseColor("#263238"))
            textSize = 11f
            setTypeface(null, Typeface.BOLD)
            setPadding(20, 8, 20, 8)
        }

        topRow.addView(title)
        topRow.addView(statusPill)
        header.addView(topRow)

        subText = TextView(this).apply {
            text = "Leave RT-950 Pro (Bluetooth ON) in back bathroom. Tap Scan & Connect to link 'walkie-talkie'."
            setTextColor(Color.parseColor("#90A4AE"))
            textSize = 13f
            setPadding(0, 14, 0, 20)
        }
        header.addView(subText)

        val btnRow = LinearLayout(this).apply {
            orientation = LinearLayout.HORIZONTAL
        }

        connectBtn = Button(this).apply {
            text = "Scan & Connect"
            setBackgroundColor(Color.parseColor("#00838F"))
            setTextColor(Color.WHITE)
            setTypeface(null, Typeface.BOLD)
            layoutParams = LinearLayout.LayoutParams(0, ViewGroup.LayoutParams.WRAP_CONTENT, 1.2f).apply {
                marginEnd = 10
            }
            setOnClickListener { ensurePermissionsAndScan() }
        }

        pollBtn = Button(this).apply {
            text = "Poll APRS"
            setBackgroundColor(Color.parseColor("#1E2D45"))
            setTextColor(Color.parseColor("#00E5FF"))
            setTypeface(null, Typeface.BOLD)
            layoutParams = LinearLayout.LayoutParams(0, ViewGroup.LayoutParams.WRAP_CONTENT, 1f).apply {
                marginEnd = 10
            }
            setOnClickListener { sendFerritePollSequence(resetSeen = true) }
        }

        modeBtn = Button(this).apply {
            text = "Smart"
            setBackgroundColor(Color.parseColor("#1E2D45"))
            setTextColor(Color.parseColor("#FFD54F"))
            setTypeface(null, Typeface.BOLD)
            layoutParams = LinearLayout.LayoutParams(0, ViewGroup.LayoutParams.WRAP_CONTENT, 0.8f)
            setOnClickListener {
                showAllText = !showAllText
                modeBtn.text = if (showAllText) "All Text" else "Smart"
                sendFerritePollSequence(resetSeen = true)
            }
        }

        btnRow.addView(connectBtn)
        btnRow.addView(pollBtn)
        btnRow.addView(modeBtn)
        header.addView(btnRow)
        root.addView(header)

        // Stats Bar
        val statsRow = LinearLayout(this).apply {
            orientation = LinearLayout.HORIZONTAL
            setPadding(0, 20, 0, 20)
        }

        fun makeStat(label: String, colorHex: String): Pair<LinearLayout, TextView> {
            val box = LinearLayout(this).apply {
                orientation = LinearLayout.VERTICAL
                gravity = Gravity.CENTER
                setBackgroundColor(Color.parseColor("#0F1724"))
                setPadding(12, 18, 12, 18)
                layoutParams = LinearLayout.LayoutParams(0, ViewGroup.LayoutParams.WRAP_CONTENT, 1f).apply {
                    marginEnd = 12
                }
            }
            val num = TextView(this).apply {
                text = "0"
                setTextColor(Color.parseColor(colorHex))
                textSize = 20f
                setTypeface(null, Typeface.BOLD)
                gravity = Gravity.CENTER
            }
            val lbl = TextView(this).apply {
                text = label
                setTextColor(Color.parseColor("#90A4AE"))
                textSize = 11f
                gravity = Gravity.CENTER
            }
            box.addView(num)
            box.addView(lbl)
            return Pair(box, num)
        }

        val (b1, n1) = makeStat("ACARS", "#00E5FF")
        val (b2, n2) = makeStat("APRS", "#00E676")
        val (b3, n3) = makeStat("FRAMES", "#FFD54F")
        acarsCountTv = n1
        aprsCountTv = n2
        frameCountTv = n3
        statsRow.addView(b1)
        statsRow.addView(b2)
        statsRow.addView(b3)
        root.addView(statsRow)

        val scroll = ScrollView(this).apply {
            layoutParams = LinearLayout.LayoutParams(
                ViewGroup.LayoutParams.MATCH_PARENT,
                0,
                1f
            )
        }
        feedLayout = LinearLayout(this).apply {
            orientation = LinearLayout.VERTICAL
        }
        scroll.addView(feedLayout)
        root.addView(scroll)

        setContentView(root)
    }

    private fun ensurePermissionsAndScan() {
        val needed = mutableListOf<String>()
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.S) {
            if (ContextCompat.checkSelfPermission(this, Manifest.permission.BLUETOOTH_SCAN) != PackageManager.PERMISSION_GRANTED) {
                needed.add(Manifest.permission.BLUETOOTH_SCAN)
            }
            if (ContextCompat.checkSelfPermission(this, Manifest.permission.BLUETOOTH_CONNECT) != PackageManager.PERMISSION_GRANTED) {
                needed.add(Manifest.permission.BLUETOOTH_CONNECT)
            }
        } else {
            if (ContextCompat.checkSelfPermission(this, Manifest.permission.ACCESS_FINE_LOCATION) != PackageManager.PERMISSION_GRANTED) {
                needed.add(Manifest.permission.ACCESS_FINE_LOCATION)
            }
        }
        if (needed.isNotEmpty()) {
            permLauncher.launch(needed.toTypedArray())
        } else {
            startBleScan()
        }
    }

    @SuppressLint("MissingPermission")
    private fun startBleScan() {
        val adapter = btAdapter ?: run {
            subText.text = "Bluetooth adapter unavailable on this device."
            return
        }
        if (!adapter.isEnabled) {
            subText.text = "Turn on Bluetooth on your phone first, then tap Scan & Connect."
            return
        }
        if (isScanning) return
        isScanning = true
        statusPill.text = "SCANNING..."
        statusPill.setTextColor(Color.parseColor("#FFD54F"))
        subText.text = "Scanning BLE Service 0xFFE0 for 'walkie-talkie'..."

        val scanner = adapter.bluetoothLeScanner
        val filter = ScanFilter.Builder().setServiceUuid(ParcelUuid(SVC_FFE0)).build()
        val settings = ScanSettings.Builder().setScanMode(ScanSettings.SCAN_MODE_LOW_LATENCY).build()

        scanner.startScan(listOf(filter), settings, scanCallback)
        handler.postDelayed({
            if (isScanning) {
                scanner.stopScan(scanCallback)
                isScanning = false
                if (!isConnected) {
                    statusPill.text = "NOT FOUND"
                    subText.text = "Didn't see 'walkie-talkie' yet. Check Bluetooth ON in RT-950 Pro menu and tap Scan."
                }
            }
        }, 12000)
    }

    private val scanCallback = object : ScanCallback() {
        @SuppressLint("MissingPermission")
        override fun onScanResult(callbackType: Int, result: ScanResult) {
            val dev = result.device ?: return
            if (isScanning) {
                btAdapter?.bluetoothLeScanner?.stopScan(this)
                isScanning = false
            }
            runOnUiThread {
                statusPill.text = "CONNECTING..."
                subText.text = "Found ${dev.name ?: "walkie-talkie"} (${dev.address}) — opening GATT..."
            }
            gatt?.close()
            gatt = dev.connectGatt(this@MainActivity, false, gattCallback, BluetoothDevice.TRANSPORT_LE)
        }
    }

    private val gattCallback = object : BluetoothGattCallback() {
        @SuppressLint("MissingPermission")
        override fun onConnectionStateChange(g: BluetoothGatt, status: Int, newState: Int) {
            if (newState == BluetoothProfile.STATE_CONNECTED) {
                isConnected = true
                txSeq = 1
                runOnUiThread {
                    statusPill.text = "DISCOVERING"
                    subText.text = "Connected to ${g.device.name ?: "walkie-talkie"} — discovering 0xFFE0 services..."
                }
                g.discoverServices()
            } else if (newState == BluetoothProfile.STATE_DISCONNECTED) {
                isConnected = false
                writingNow = false
                writeQueue.clear()
                runOnUiThread {
                    statusPill.text = "DISCONNECTED"
                    statusPill.setTextColor(Color.parseColor("#FF5252"))
                    connectBtn.text = "Reconnect"
                    connectBtn.setBackgroundColor(Color.parseColor("#00838F"))
                    subText.text = "Disconnected from RT-950 Pro (out of range or radio turned off)."
                }
            }
        }

        @SuppressLint("MissingPermission")
        override fun onServicesDiscovered(g: BluetoothGatt, status: Int) {
            val svc = g.getService(SVC_FFE0)
            if (svc == null) {
                runOnUiThread { subText.text = "Service 0xFFE0 not found on device." }
                return
            }
            dataChar = svc.getCharacteristic(CHR_FFE1)
            unlockChar = svc.getCharacteristic(CHR_FF31)

            unlockChar?.let { uch ->
                val unlockBytes = ByteArray(20)
                unlockBytes[0] = 0x3F
                unlockBytes[1] = 0x3F
                unlockBytes[2] = 0x3F
                unlockBytes[3] = 0x3F
                unlockBytes[4] = 0x02
                val rnd = ByteArray(15)
                SecureRandom().nextBytes(rnd)
                System.arraycopy(rnd, 0, unlockBytes, 5, 15)
                uch.writeType = BluetoothGattCharacteristic.WRITE_TYPE_DEFAULT
                uch.value = unlockBytes
                g.writeCharacteristic(uch)
            }

            handler.postDelayed({
                dataChar?.let { dch ->
                    g.setCharacteristicNotification(dch, true)
                    val cccd = dch.getDescriptor(CCCD_UUID)
                    if (cccd != null) {
                        cccd.value = BluetoothGattDescriptor.ENABLE_NOTIFICATION_VALUE
                        g.writeDescriptor(cccd)
                    } else {
                        onReadyForFerriteSession()
                    }
                }
            }, 220)
        }

        override fun onDescriptorWrite(g: BluetoothGatt, descriptor: BluetoothGattDescriptor, status: Int) {
            if (descriptor.uuid == CCCD_UUID) {
                onReadyForFerriteSession()
            }
        }

        override fun onCharacteristicWrite(g: BluetoothGatt, characteristic: BluetoothGattCharacteristic, status: Int) {
            writingNow = false
            handler.postDelayed({ pumpWriteQueue() }, 18)
        }

        override fun onCharacteristicChanged(g: BluetoothGatt, characteristic: BluetoothGattCharacteristic) {
            if (characteristic.uuid == CHR_FFE1) {
                val bytes = characteristic.value ?: return
                handleIncomingBleBytes(bytes)
            }
        }
    }

    private fun crc16Xmodem(data: ByteArray): Int {
        var crc = 0x0000
        for (b in data) {
            crc = crc xor ((b.toInt() and 0xFF) shl 8)
            for (bit in 0 until 8) {
                crc = if ((crc and 0x8000) != 0) {
                    ((crc shl 1) xor 0x1021) and 0xFFFF
                } else {
                    (crc shl 1) and 0xFFFF
                }
            }
        }
        return crc
    }

    private fun cobsEncodePacket(cmd: Int, seq: Int, payload: ByteArray): ByteArray {
        val raw = ByteArrayOutputStream()
        raw.write(cmd and 0xFF)
        raw.write(seq and 0xFF)
        raw.write(payload)
        val crc = crc16Xmodem(raw.toByteArray())
        // Little-endian CRC16 verified from captured Ferrite frames (02 02 -> 2f 5b)
        raw.write(crc and 0xFF)
        raw.write((crc shr 8) and 0xFF)

        val src = raw.toByteArray()
        val out = ByteArrayOutputStream()
        var codeIdx = 0
        out.write(0)
        var code = 1
        for (b in src) {
            if (b == 0.toByte()) {
                val arr = out.toByteArray()
                arr[codeIdx] = code.toByte()
                out.reset()
                out.write(arr)
                codeIdx = out.size()
                out.write(0)
                code = 1
            } else {
                out.write(b.toInt() and 0xFF)
                code++
                if (code == 0xFF) {
                    val arr = out.toByteArray()
                    arr[codeIdx] = code.toByte()
                    out.reset()
                    out.write(arr)
                    codeIdx = out.size()
                    out.write(0)
                    code = 1
                }
            }
        }
        val finalArr = out.toByteArray()
        finalArr[codeIdx] = code.toByte()
        val result = ByteArray(finalArr.size + 1)
        System.arraycopy(finalArr, 0, result, 0, finalArr.size)
        result[finalArr.size] = 0x00
        return result
    }

    private fun nextSeq(): Int {
        val s = txSeq
        txSeq = (txSeq % 254) + 1
        return s
    }

    private fun onReadyForFerriteSession() {
        runOnUiThread {
            statusPill.text = "LIVE BLE"
            statusPill.setTextColor(Color.parseColor("#00E676"))
            connectBtn.text = "Connected"
            connectBtn.setBackgroundColor(Color.parseColor("#2E7D32"))
            subText.text = "Connected & unlocked — polling stored APRS stations & live ACARS..."
        }
        sendFerritePollSequence(resetSeen = false)
    }

    private fun sendFerritePollSequence(resetSeen: Boolean) {
        if (!isConnected || dataChar == null) return
        if (resetSeen) {
            seenStrings.clear()
        }
        txSeq = 1
        val pktOpen = byteArrayOf(0x03, 0x00)
        val pktTakeCable = hexToBytes("0401010101010101010101124665727269746520436f6e736f6c65350c00")
        nextSeq() // seq 1 consumed by take_cable
        val pktInfo = cobsEncodePacket(0x02, nextSeq(), byteArrayOf())
        val pktHeard = cobsEncodePacket(0x50, nextSeq(), byteArrayOf(0x00))
        val pktMsgs = cobsEncodePacket(0x63, nextSeq(), byteArrayOf(0x00, 0x00))
        val pktUi = cobsEncodePacket(0x19, nextSeq(), byteArrayOf(0x33, 0x03))

        enqueueBlePacket(pktOpen)
        enqueueBlePacket(pktTakeCable)
        enqueueBlePacket(pktInfo)
        enqueueBlePacket(pktHeard)
        enqueueBlePacket(pktMsgs)
        enqueueBlePacket(pktUi)
    }

    private fun enqueueBlePacket(pkt: ByteArray) {
        var idx = 0
        while (idx < pkt.size) {
            val end = minOf(pkt.size, idx + 20)
            writeQueue.addLast(pkt.copyOfRange(idx, end))
            idx = end
        }
        if (!writingNow) pumpWriteQueue()
    }

    @SuppressLint("MissingPermission")
    private fun pumpWriteQueue() {
        val g = gatt ?: return
        val dch = dataChar ?: return
        if (writingNow || writeQueue.isEmpty()) return
        val nextChunk = writeQueue.removeFirst()
        writingNow = true
        dch.writeType = BluetoothGattCharacteristic.WRITE_TYPE_NO_RESPONSE
        dch.value = nextChunk
        if (!g.writeCharacteristic(dch)) {
            writingNow = false
        }
    }

    private fun cobsDecode(encoded: ByteArray): ByteArray {
        val out = ByteArrayOutputStream()
        var idx = 0
        while (idx < encoded.size) {
            val code = encoded[idx].toInt() and 0xFF
            if (code == 0) break
            idx++
            for (i in 1 until code) {
                if (idx >= encoded.size) break
                out.write(encoded[idx].toInt())
                idx++
            }
            if (code < 0xFF && idx < encoded.size) {
                out.write(0)
            }
        }
        return out.toByteArray()
    }

    private fun handleIncomingBleBytes(chunk: ByteArray) {
        for (b in chunk) {
            if (b == 0.toByte()) {
                val rawCobs = rxFrameBuf.toByteArray()
                rxFrameBuf.reset()
                if (rawCobs.isNotEmpty()) {
                    val decoded = cobsDecode(rawCobs)
                    processDecodedFrame(decoded)
                }
            } else {
                rxFrameBuf.write(b.toInt())
                if (rxFrameBuf.size() > 8192) rxFrameBuf.reset()
            }
        }
    }

    private fun processDecodedFrame(frame: ByteArray) {
        if (frame.isEmpty()) return
        frameCount++
        val ty = frame[0].toInt() and 0xFF
        val ascii = String(frame, Charsets.ISO_8859_1)

        val quotedRegex = Regex(""""([^"]{2,64})"""")
        val runsRegex = Regex("""[ -~]{4,}""")
        val aprsRegex = Regex("""([A-Z0-9]{3,9}(?:-[0-9]{1,2})?>[A-Z0-9-]+(?:,[A-Z0-9*-]+)*:[^
]+)""")
        val callsignRegex = Regex("""([A-Z]{1,2}\d[A-Z]{1,3}(?:-\d{1,2})?|N\d{1,5}[A-Z]{0,2}|[A-Z]{2}\d{2,4})""")

        val candidates = LinkedHashSet<String>()
        for (m in quotedRegex.findAll(ascii)) {
            val q = m.groupValues[1].trim()
            if (q.length >= 2 && q !in setOf("Home", "A", "B", "FM", "NFM", "AM", "W", "H", "M", "L")) {
                candidates.add(q)
            }
        }
        for (m in runsRegex.findAll(ascii)) {
            val r = m.value.trim()
            if (!r.startsWith("screen ") && !r.startsWith("state ") && !r.startsWith("t ")) {
                candidates.add(r)
            }
        }

        runOnUiThread {
            frameCountTv.text = frameCount.toString()
            for (r in candidates) {
                val aprs = aprsRegex.find(r)
                if (aprs != null) {
                    val full = aprs.value
                    if (seenStrings.add(full)) {
                        aprsCount++
                        aprsCountTv.text = aprsCount.toString()
                        addPacketCard("APRS", full.substringBefore(">"), full, "#00E676")
                    }
                    continue
                }
                val cs = callsignRegex.find(r)
                if (cs != null && !r.contains("Ferrite")) {
                    if (seenStrings.add(r)) {
                        if (r.contains("/") || r.contains("ACARS") || r.matches(Regex(""".*[A-Z]{2}\d{2,4}.*"""))) {
                            acarsCount++
                            acarsCountTv.text = acarsCount.toString()
                            addPacketCard("ACARS", cs.value, r, "#00E5FF")
                        } else {
                            aprsCount++
                            aprsCountTv.text = aprsCount.toString()
                            addPacketCard("APRS / STATION", cs.value, r, "#00E676")
                        }
                    }
                    continue
                }
                if (showAllText && r.length >= 3 && seenStrings.add(r)) {
                    val tag = "RX 0x${ty.toString(16).uppercase()}"
                    addPacketCard(tag, r.take(28), r, "#FFD54F")
                }
            }
        }
    }

    private fun addPacketCard(kind: String, headerTitle: String, bodyText: String, accentHex: String) {
        val ts = SimpleDateFormat("HH:mm:ss", Locale.US).format(Date())
        val card = LinearLayout(this).apply {
            orientation = LinearLayout.VERTICAL
            setBackgroundColor(Color.parseColor("#0F1724"))
            setPadding(28, 22, 28, 22)
            layoutParams = LinearLayout.LayoutParams(
                ViewGroup.LayoutParams.MATCH_PARENT,
                ViewGroup.LayoutParams.WRAP_CONTENT
            ).apply {
                bottomMargin = 18
            }
        }

        val top = LinearLayout(this).apply {
            orientation = LinearLayout.HORIZONTAL
        }
        val badge = TextView(this).apply {
            text = kind
            setTextColor(Color.parseColor(accentHex))
            textSize = 11f
            setTypeface(null, Typeface.BOLD)
            layoutParams = LinearLayout.LayoutParams(0, ViewGroup.LayoutParams.WRAP_CONTENT, 1f)
        }
        val timeTv = TextView(this).apply {
            text = ts
            setTextColor(Color.parseColor("#90A4AE"))
            textSize = 11f
            typeface = Typeface.MONOSPACE
        }
        top.addView(badge)
        top.addView(timeTv)

        val callTv = TextView(this).apply {
            text = headerTitle
            setTextColor(Color.WHITE)
            textSize = 17f
            setTypeface(null, Typeface.BOLD)
            setPadding(0, 6, 0, 6)
        }

        val bodyTv = TextView(this).apply {
            text = bodyText
            setTextColor(Color.parseColor("#E0F7FA"))
            textSize = 14f
            typeface = Typeface.MONOSPACE
        }

        card.addView(top)
        card.addView(callTv)
        card.addView(bodyTv)
        feedLayout.addView(card, 0)
        if (feedLayout.childCount > 150) {
            feedLayout.removeViewAt(feedLayout.childCount - 1)
        }
    }

    private fun hexToBytes(hex: String): ByteArray {
        val clean = hex.replace(" ", "")
        val out = ByteArray(clean.length / 2)
        for (i in out.indices) {
            out[i] = clean.substring(i * 2, i * 2 + 2).toInt(16).toByte()
        }
        return out
    }
}
