package ai.visionagent.probe;

import android.accessibilityservice.AccessibilityServiceInfo;
import android.app.Instrumentation;
import android.app.UiAutomation;
import android.graphics.Bitmap;
import android.graphics.Rect;
import android.net.LocalServerSocket;
import android.net.LocalSocket;
import android.os.Bundle;
import android.os.SystemClock;
import android.util.Log;
import android.util.Xml;
import android.view.accessibility.AccessibilityNodeInfo;
import android.view.accessibility.AccessibilityWindowInfo;

import org.json.JSONArray;
import org.json.JSONObject;
import org.xmlpull.v1.XmlSerializer;

import java.io.BufferedInputStream;
import java.io.ByteArrayOutputStream;
import java.io.DataOutputStream;
import java.io.IOException;
import java.io.InputStream;
import java.io.StringWriter;
import java.nio.charset.StandardCharsets;
import java.util.ArrayList;
import java.util.List;

/**
 * VisionAgent probe: a long-lived UiAutomation session that answers a closed
 * set of read-only commands over a local socket, so the host doesn't pay
 * `uiautomator dump`'s ~2s process start + idle wait, or `screencap`'s
 * full-resolution PNG encode, on every action.
 *
 * Started by the host with:
 *   am instrument -w -e token <hex> ai.visionagent.probe/.ProbeInstrumentation
 * and reached through `adb forward tcp:N localabstract:visionagent_probe`.
 *
 * Safety: there is no shell, no input injection and no file access here --
 * only `ping`, `hierarchy`, `screenshot` and `settle`, all read-only. Every
 * request must carry the per-run token passed via instrumentation args,
 * because any app on the device can connect to an abstract socket. The
 * session ends when the host kills `am instrument` or sends `quit`.
 *
 * Wire format: request = one line of JSON. Response = 4-byte big-endian
 * header length, a JSON header, then the binary blobs the header lists, in
 * order.
 */
public class ProbeInstrumentation extends Instrumentation {
    private static final String TAG = "VisionAgentProbe";
    private static final String SOCKET_PREFIX = "visionagent_probe_";
    private static final int VERSION = 2;
    private static final int MAX_REQUEST_BYTES = 64 * 1024;

    private static final int THUMB_WIDTH = 64;
    private static final double STATUS_BAR_FRACTION = 0.04;
    private static final int MAX_SETTLE_FRAMES = 60;
    private static final int MAX_BUFFERED_FRAMES = 150;

    private String token;
    private String socketName;
    private UiAutomation automation;

    @Override
    public void onCreate(Bundle arguments) {
        super.onCreate(arguments);
        token = arguments != null ? arguments.getString("token") : null;
        String suffix = arguments != null ? arguments.getString("socket") : null;
        // Per-run socket name: a fixed abstract name could be squatted by any
        // app (which would then receive our token and could feed fake UI).
        socketName = suffix != null && suffix.matches("[0-9a-f]{16,64}") ? SOCKET_PREFIX + suffix : null;
        start();
    }

    @Override
    public void onStart() {
        Bundle result = new Bundle();
        if (token == null || token.length() < 16 || socketName == null) {
            result.putString("error", "missing token or socket");
            finish(1, result);
            return;
        }
        automation = getUiAutomation(UiAutomation.FLAG_DONT_SUPPRESS_ACCESSIBILITY_SERVICES);
        AccessibilityServiceInfo info = automation.getServiceInfo();
        info.flags |= AccessibilityServiceInfo.FLAG_INCLUDE_NOT_IMPORTANT_VIEWS
                | AccessibilityServiceInfo.FLAG_REPORT_VIEW_IDS
                | AccessibilityServiceInfo.FLAG_RETRIEVE_INTERACTIVE_WINDOWS;
        automation.setServiceInfo(info);

        try (LocalServerSocket server = new LocalServerSocket(socketName)) {
            Log.i(TAG, "listening on @" + socketName);
            boolean running = true;
            while (running) {
                try (LocalSocket client = server.accept()) {
                    running = serve(client);
                } catch (Exception e) {
                    Log.w(TAG, "connection failed", e);
                }
            }
        } catch (Exception e) {
            Log.e(TAG, "server failed", e);
            result.putString("error", String.valueOf(e));
        }
        finish(0, result);
    }

    /** Serves requests on one connection until it closes. Returns false on `quit`. */
    private boolean serve(LocalSocket client) throws Exception {
        InputStream in = new BufferedInputStream(client.getInputStream());
        DataOutputStream out = new DataOutputStream(client.getOutputStream());
        String line;
        while ((line = readLine(in)) != null) {
            JSONObject req;
            try {
                req = new JSONObject(line);
            } catch (Exception e) {
                respondError(out, "bad request");
                continue;
            }
            if (!token.equals(req.optString("token"))) {
                respondError(out, "unauthorized");
                return true; // drop this connection, keep serving
            }
            String cmd = req.optString("cmd");
            try {
                switch (cmd) {
                    case "ping":
                        respond(out, new JSONObject().put("version", VERSION), new ArrayList<byte[]>());
                        break;
                    case "hierarchy":
                        hierarchy(out);
                        break;
                    case "screenshot":
                        screenshot(out, req);
                        break;
                    case "settle":
                        settle(out, req);
                        break;
                    case "quit":
                        respond(out, new JSONObject().put("bye", true), new ArrayList<byte[]>());
                        return false;
                    default:
                        respondError(out, "unknown command");
                }
            } catch (Exception e) {
                Log.w(TAG, "command " + cmd + " failed", e);
                respondError(out, cmd + " failed: " + e);
            }
        }
        return true;
    }

    /** One request line, capped at MAX_REQUEST_BYTES so a peer can't make us buffer without bound. */
    private static String readLine(InputStream in) throws IOException {
        ByteArrayOutputStream buf = new ByteArrayOutputStream();
        int b;
        while ((b = in.read()) != -1) {
            if (b == '\n') return buf.toString("UTF-8");
            if (buf.size() >= MAX_REQUEST_BYTES) throw new IOException("request too long");
            buf.write(b);
        }
        return buf.size() > 0 ? buf.toString("UTF-8") : null;
    }

    // -- commands ---------------------------------------------------------------

    private void hierarchy(DataOutputStream out) throws Exception {
        byte[] xml = dumpHierarchy().getBytes(StandardCharsets.UTF_8);
        List<byte[]> blobs = new ArrayList<>();
        blobs.add(xml);
        respond(out, new JSONObject().put("lens", new JSONArray().put(xml.length)), blobs);
    }

    private void screenshot(DataOutputStream out, JSONObject req) throws Exception {
        int quality = clamp(req.optInt("quality", 88), 30, 100);
        int maxDim = clamp(req.optInt("max_dim", 0), 0, 8192);
        Bitmap bmp = capture();
        int w = bmp.getWidth(), h = bmp.getHeight();
        byte[] jpeg = encode(bmp, quality, maxDim);
        bmp.recycle();
        List<byte[]> blobs = new ArrayList<>();
        blobs.add(jpeg);
        respond(out, new JSONObject().put("width", w).put("height", h)
                .put("lens", new JSONArray().put(jpeg.length)), blobs);
    }

    /**
     * Captures frames as fast as the device allows until the screen has been
     * unchanged for `stable_ms` (or `max_ms` passes), then returns the burst
     * (downscaled) plus one full-quality final frame and, optionally, the
     * hierarchy -- one round trip for what used to be ~4 screencaps + a dump.
     */
    private void settle(DataOutputStream out, JSONObject req) throws Exception {
        int maxMs = clamp(req.optInt("max_ms", 4000), 100, 15000);
        int stableMs = clamp(req.optInt("stable_ms", 300), 0, 5000);
        double threshold = Math.max(0, Math.min(1, req.optDouble("threshold", 0.004)));
        int frameQuality = clamp(req.optInt("frame_quality", 70), 30, 100);
        int frameMaxDim = clamp(req.optInt("frame_max_dim", 960), 64, 8192);
        int finalQuality = clamp(req.optInt("final_quality", 88), 30, 100);
        int maxFrames = clamp(req.optInt("max_frames", MAX_SETTLE_FRAMES), 1, MAX_SETTLE_FRAMES);
        boolean withHierarchy = req.optBoolean("hierarchy", true);

        long start = SystemClock.uptimeMillis();
        List<byte[]> frames = new ArrayList<>();
        List<Long> times = new ArrayList<>();
        int[] prev = null;
        long lastChange = 0;
        long stableSince = 0;
        boolean timedOut = false;
        Bitmap last = null;
        while (true) {
            Bitmap bmp = capture();
            long now = SystemClock.uptimeMillis() - start;
            int[] thumb = thumbnail(bmp);
            if (prev != null && diff(prev, thumb) > threshold) {
                lastChange = now;
                stableSince = now;
            }
            if (frames.size() < MAX_BUFFERED_FRAMES) {
                frames.add(encode(bmp, frameQuality, frameMaxDim));
                times.add(now);
            } else {
                // Buffer full on a never-settling screen: keep the newest
                // frame in the last slot so the burst ends on the final state.
                frames.set(MAX_BUFFERED_FRAMES - 1, encode(bmp, frameQuality, frameMaxDim));
                times.set(MAX_BUFFERED_FRAMES - 1, now);
            }
            if (last != null) last.recycle();
            last = bmp;
            prev = thumb;
            if (frames.size() > 1 && now - stableSince >= stableMs) break;
            if (now >= maxMs) {
                timedOut = true;
                lastChange = now;
                break;
            }
        }
        int w = last.getWidth(), h = last.getHeight();
        byte[] finalJpeg = encode(last, finalQuality, 0);
        last.recycle();

        // Thin evenly to max_frames (first and last always kept) on the
        // device, so only the frames the host will use cross USB.
        List<Integer> keep = thin(frames.size(), maxFrames);
        List<byte[]> blobs = new ArrayList<>();
        JSONArray lens = new JSONArray();
        JSONArray keptTimes = new JSONArray();
        for (int i : keep) {
            blobs.add(frames.get(i));
            lens.put(frames.get(i).length);
            keptTimes.put(times.get(i));
        }
        blobs.add(finalJpeg);
        lens.put(finalJpeg.length);
        if (withHierarchy) {
            byte[] xml = dumpHierarchy().getBytes(StandardCharsets.UTF_8);
            blobs.add(xml);
            lens.put(xml.length);
        }
        respond(out, new JSONObject()
                .put("settle_ms", lastChange)
                .put("timed_out", timedOut)
                .put("frame_times", keptTimes)
                .put("frames", keep.size())
                .put("captured", frames.size())
                .put("width", w)
                .put("height", h)
                .put("hierarchy", withHierarchy)
                .put("lens", lens), blobs);
    }

    // -- capture helpers ------------------------------------------------------------

    private Bitmap capture() {
        Bitmap bmp = automation.takeScreenshot();
        if (bmp == null) throw new IllegalStateException("takeScreenshot returned null");
        if (bmp.getConfig() == Bitmap.Config.HARDWARE) {
            Bitmap soft = bmp.copy(Bitmap.Config.ARGB_8888, false);
            bmp.recycle();
            bmp = soft;
        }
        return bmp;
    }

    private static byte[] encode(Bitmap bmp, int quality, int maxDim) {
        Bitmap src = bmp;
        int w = bmp.getWidth(), h = bmp.getHeight();
        if (maxDim > 0 && Math.max(w, h) > maxDim) {
            double scale = (double) maxDim / Math.max(w, h);
            src = Bitmap.createScaledBitmap(bmp, (int) Math.round(w * scale), (int) Math.round(h * scale), true);
        }
        ByteArrayOutputStream buf = new ByteArrayOutputStream();
        src.compress(Bitmap.CompressFormat.JPEG, quality, buf);
        if (src != bmp) src.recycle();
        return buf.toByteArray();
    }

    /** Grayscale 64px-wide thumbnail with the status-bar strip cropped -- same
     *  comparison the host-side fallback (audit/transition.py) uses. */
    private static int[] thumbnail(Bitmap bmp) {
        int w = bmp.getWidth(), h = bmp.getHeight();
        int top = (int) (h * STATUS_BAR_FRACTION);
        int ch = Math.max(1, h - top);
        int tw = Math.min(THUMB_WIDTH, w);
        int th = Math.max(1, Math.round((float) ch * tw / w));
        Bitmap cropped = Bitmap.createBitmap(bmp, 0, top, w, ch);
        Bitmap small = Bitmap.createScaledBitmap(cropped, tw, th, true);
        int[] px = new int[tw * th];
        small.getPixels(px, 0, tw, 0, 0, tw, th);
        if (cropped != bmp) cropped.recycle();
        small.recycle();
        int[] gray = new int[px.length];
        for (int i = 0; i < px.length; i++) {
            int c = px[i];
            gray[i] = (((c >> 16) & 0xff) * 299 + ((c >> 8) & 0xff) * 587 + (c & 0xff) * 114) / 1000;
        }
        return gray;
    }

    /** Same as audit/transition.py's thin_frames. */
    private static List<Integer> thin(int n, int max) {
        List<Integer> out = new ArrayList<>();
        if (n <= max) {
            for (int i = 0; i < n; i++) out.add(i);
            return out;
        }
        if (max <= 1) {
            out.add(n - 1);
            return out;
        }
        for (int i = 0; i < max; i++) {
            int idx = (int) Math.round((double) i * (n - 1) / (max - 1));
            if (out.isEmpty() || out.get(out.size() - 1) != idx) out.add(idx);
        }
        return out;
    }

    private static double diff(int[] a, int[] b) {
        if (a.length != b.length) return 1.0;
        long sum = 0;
        for (int i = 0; i < a.length; i++) sum += Math.abs(a[i] - b[i]);
        return sum / (255.0 * a.length);
    }

    // -- hierarchy (uiautomator-dump-compatible XML) -----------------------------------

    private String dumpHierarchy() throws Exception {
        AccessibilityNodeInfo root = automation.getRootInActiveWindow();
        if (root == null) {
            // No active window root (transient during transitions) -- fall
            // back to the topmost application window.
            for (AccessibilityWindowInfo win : automation.getWindows()) {
                if (win.getType() == AccessibilityWindowInfo.TYPE_APPLICATION && win.getRoot() != null) {
                    root = win.getRoot();
                    break;
                }
            }
        }
        StringWriter writer = new StringWriter();
        XmlSerializer xml = Xml.newSerializer();
        xml.setOutput(writer);
        xml.startDocument("UTF-8", true);
        xml.startTag("", "hierarchy");
        xml.attribute("", "rotation", "0");
        if (root != null) {
            Rect clip = new Rect();
            root.getBoundsInScreen(clip);
            dumpNode(xml, root, 0, clip);
        }
        xml.endTag("", "hierarchy");
        xml.endDocument();
        return writer.toString();
    }

    private static void dumpNode(XmlSerializer xml, AccessibilityNodeInfo node, int index, Rect clip) throws Exception {
        xml.startTag("", "node");
        xml.attribute("", "index", Integer.toString(index));
        xml.attribute("", "text", safe(node.getText()));
        xml.attribute("", "resource-id", safe(node.getViewIdResourceName()));
        xml.attribute("", "class", safe(node.getClassName()));
        xml.attribute("", "package", safe(node.getPackageName()));
        xml.attribute("", "content-desc", safe(node.getContentDescription()));
        xml.attribute("", "checkable", Boolean.toString(node.isCheckable()));
        xml.attribute("", "checked", Boolean.toString(node.isChecked()));
        xml.attribute("", "clickable", Boolean.toString(node.isClickable()));
        xml.attribute("", "enabled", Boolean.toString(node.isEnabled()));
        xml.attribute("", "focusable", Boolean.toString(node.isFocusable()));
        xml.attribute("", "focused", Boolean.toString(node.isFocused()));
        xml.attribute("", "scrollable", Boolean.toString(node.isScrollable()));
        xml.attribute("", "long-clickable", Boolean.toString(node.isLongClickable()));
        xml.attribute("", "password", Boolean.toString(node.isPassword()));
        xml.attribute("", "selected", Boolean.toString(node.isSelected()));
        Rect b = new Rect();
        node.getBoundsInScreen(b);
        // Like uiautomator: clip to the window so off-window parts don't
        // report impossible bounds.
        if (!b.intersect(clip)) b.set(0, 0, 0, 0);
        xml.attribute("", "bounds", "[" + b.left + "," + b.top + "][" + b.right + "," + b.bottom + "]");
        int count = node.getChildCount();
        for (int i = 0; i < count; i++) {
            AccessibilityNodeInfo child = node.getChild(i);
            if (child == null) continue;
            if (child.isVisibleToUser()) dumpNode(xml, child, i, clip);
            child.recycle();
        }
        xml.endTag("", "node");
    }

    /** XML 1.0 can't carry most control characters; uiautomator strips them too. */
    private static String safe(CharSequence cs) {
        if (cs == null) return "";
        StringBuilder sb = new StringBuilder(cs.length());
        for (int i = 0; i < cs.length(); i++) {
            char c = cs.charAt(i);
            if (c >= 0x20 || c == '\t' || c == '\n' || c == '\r') sb.append(c);
            else sb.append('?');
        }
        return sb.toString();
    }

    // -- wire ------------------------------------------------------------------------

    private static void respond(DataOutputStream out, JSONObject header, List<byte[]> blobs) throws Exception {
        byte[] h = header.toString().getBytes(StandardCharsets.UTF_8);
        out.writeInt(h.length);
        out.write(h);
        for (byte[] blob : blobs) out.write(blob);
        out.flush();
    }

    private static void respondError(DataOutputStream out, String message) throws Exception {
        respond(out, new JSONObject().put("error", message), new ArrayList<byte[]>());
    }

    private static int clamp(int v, int lo, int hi) {
        return Math.max(lo, Math.min(hi, v));
    }
}
