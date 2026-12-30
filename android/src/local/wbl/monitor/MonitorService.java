package local.wbl.monitor;

import android.app.Notification;
import android.app.NotificationChannel;
import android.app.NotificationManager;
import android.app.PendingIntent;
import android.app.Service;
import android.content.Intent;
import android.content.pm.ServiceInfo;
import android.graphics.Color;
import android.media.AudioAttributes;
import android.media.RingtoneManager;
import android.os.Build;
import android.os.IBinder;
import android.util.Log;

import org.json.JSONArray;
import org.json.JSONObject;

import java.io.BufferedReader;
import java.io.InputStream;
import java.io.InputStreamReader;
import java.net.HttpURLConnection;
import java.net.URL;
import java.nio.charset.StandardCharsets;
import java.util.ArrayList;
import java.util.Collections;
import java.util.HashMap;
import java.util.HashSet;
import java.util.List;
import java.util.Map;
import java.util.Set;

/**
 * 前台服务：每秒轮询电脑端小组件的 /api/state，本地计算倒计时，
 * 在 10 分钟 / 1 分钟 / 10 秒 / 开抢 节点发通知响铃震动。
 */
public class MonitorService extends Service {
    static final String TAG = "WblMonitor";
    public static final String ACTION_START = "local.wbl.monitor.ACTION_START";
    public static final String EXTRA_URL = "url";
    static final String CH_ONGOING = "wbl_ongoing";
    static final String CH_ALERT = "wbl_alert";
    static final int NOTIF_ONGOING = 1001;

    volatile boolean running = false;
    volatile boolean workerAlive = false;
    volatile String baseUrl = "";
    Thread worker;

    // ---- 告警去重状态 ----
    final Set<String> fired = new HashSet<String>();
    final Map<String, Integer> prevState = new HashMap<String, Integer>();
    final Map<String, Long> prevDeadline = new HashMap<String, Long>();
    final Map<String, Integer> stage = new HashMap<String, Integer>();
    Boolean prevLoginOk = null;
    Boolean prevBrowserOk = null;
    boolean baselineDone = false;
    long loginRemindAt = 0L;
    int lastOngoingHash = 0;
    long lastOngoingAt = 0L;

    @Override
    public void onCreate() {
        super.onCreate();
        createChannels();
        State.serviceRunning = true;
    }

    @Override
    public IBinder onBind(Intent intent) {
        return null;
    }

    @Override
    public int onStartCommand(Intent intent, int flags, int startId) {
        String u = baseUrl;
        if (intent != null && intent.getStringExtra(EXTRA_URL) != null) {
            u = intent.getStringExtra(EXTRA_URL);
        }
        if (u == null) u = getSharedPreferences("wbl", MODE_PRIVATE).getString("url", "");
        baseUrl = normalizeUrl(u);
        State.baseUrl = baseUrl;
        running = true;
        Notification n = buildOngoing("正在连接电脑端小组件…");
        try {
            if (Build.VERSION.SDK_INT >= 34) {
                startForeground(NOTIF_ONGOING, n, ServiceInfo.FOREGROUND_SERVICE_TYPE_SPECIAL_USE);
            } else {
                startForeground(NOTIF_ONGOING, n);
            }
        } catch (Exception e) {
            Log.w(TAG, "startForeground failed: " + e);
        }
        if (!workerAlive) {
            workerAlive = true;
            worker = new Thread(new Runnable() {
                @Override
                public void run() {
                    loop();
                }
            }, "wbl-poll");
            worker.start();
        }
        return START_STICKY;
    }

    @Override
    public void onDestroy() {
        running = false;
        State.serviceRunning = false;
        State.bridgeConnected = false;
        if (worker != null) worker.interrupt();
        super.onDestroy();
    }

    static String normalizeUrl(String s) {
        if (s == null) return "";
        s = s.trim();
        if (s.length() == 0) return "";
        if (!s.startsWith("http://") && !s.startsWith("https://")) s = "http://" + s;
        while (s.endsWith("/")) s = s.substring(0, s.length() - 1);
        return s;
    }

    // ---------------- 通知渠道 ----------------
    void createChannels() {
        NotificationManager nm = (NotificationManager) getSystemService(NOTIFICATION_SERVICE);
        if (Build.VERSION.SDK_INT >= 26) {
            NotificationChannel on = new NotificationChannel(CH_ONGOING, "监控常驻通知", NotificationManager.IMPORTANCE_LOW);
            on.setShowBadge(false);
            on.setDescription("保持后台监控运行，不发出提示音");
            nm.createNotificationChannel(on);

            NotificationChannel al = new NotificationChannel(CH_ALERT, "开抢提醒（响铃震动）", NotificationManager.IMPORTANCE_HIGH);
            al.setDescription("倒计时提醒、开抢、登录失效等关键提醒");
            al.enableVibration(true);
            al.setVibrationPattern(new long[]{0, 300, 120, 300});
            al.enableLights(true);
            al.setLightColor(Color.RED);
            try {
                al.setSound(RingtoneManager.getDefaultUri(RingtoneManager.TYPE_NOTIFICATION),
                        new AudioAttributes.Builder()
                                .setUsage(AudioAttributes.USAGE_ALARM)
                                .setContentType(AudioAttributes.CONTENT_TYPE_SONIFICATION)
                                .build());
            } catch (Exception e) {
                Log.w(TAG, "setSound: " + e);
            }
            nm.createNotificationChannel(al);
        }
    }

    PendingIntent mainIntent() {
        Intent it = new Intent(this, MainActivity.class);
        it.setFlags(Intent.FLAG_ACTIVITY_SINGLE_TOP | Intent.FLAG_ACTIVITY_CLEAR_TOP);
        int flags = PendingIntent.FLAG_UPDATE_CURRENT;
        if (Build.VERSION.SDK_INT >= 23) flags |= PendingIntent.FLAG_IMMUTABLE;
        return PendingIntent.getActivity(this, 0, it, flags);
    }

    Notification buildOngoing(String text) {
        Notification.Builder b;
        if (Build.VERSION.SDK_INT >= 26) b = new Notification.Builder(this, CH_ONGOING);
        else b = new Notification.Builder(this);
        b.setSmallIcon(R.drawable.ic_stat_wbl)
                .setContentTitle("万宝楼开抢监控运行中")
                .setContentText(text)
                .setOngoing(true)
                .setContentIntent(mainIntent());
        if (Build.VERSION.SDK_INT >= 26) {
            b.setStyle(new Notification.BigTextStyle().bigText(text));
        }
        return b.build();
    }

    void updateOngoing(String text, boolean force) {
        int h = text.hashCode();
        long now = System.currentTimeMillis();
        if (!force && h == lastOngoingHash && now - lastOngoingAt < 5000) return;
        lastOngoingHash = h;
        lastOngoingAt = now;
        try {
            NotificationManager nm = (NotificationManager) getSystemService(NOTIFICATION_SERVICE);
            nm.notify(NOTIF_ONGOING, buildOngoing(text));
        } catch (Exception e) {
            Log.w(TAG, "notify ongoing: " + e);
        }
    }

    void alert(String key, String title, String text) {
        Log.i(TAG, "[ALERT] " + key + " | " + title + " | " + text);
        try {
            NotificationManager nm = (NotificationManager) getSystemService(NOTIFICATION_SERVICE);
            Notification.Builder b;
            if (Build.VERSION.SDK_INT >= 26) b = new Notification.Builder(this, CH_ALERT);
            else b = new Notification.Builder(this);
            b.setSmallIcon(R.drawable.ic_stat_wbl)
                    .setContentTitle(title)
                    .setContentText(text)
                    .setStyle(new Notification.BigTextStyle().bigText(text))
                    .setAutoCancel(true)
                    .setContentIntent(mainIntent())
                    .setCategory(Notification.CATEGORY_ALARM)
                    .setPriority(Notification.PRIORITY_HIGH)
                    .setDefaults(Notification.DEFAULT_ALL);
            int id = 2000 + (key.hashCode() & 0x0FFFFFFF);
            nm.notify(id, b.build());
        } catch (Exception e) {
            Log.w(TAG, "alert notify: " + e);
        }
    }

    // ---------------- 轮询主循环 ----------------
    void loop() {
        int fail = 0;
        while (running) {
            long t0 = System.currentTimeMillis();
            String body = null;
            if (baseUrl.length() > 0) body = httpGet(baseUrl + "/api/state", 2500);
            if (body != null) {
                try {
                    handleState(new JSONObject(body));
                    fail = 0;
                } catch (Exception e) {
                    Log.w(TAG, "parse state: " + e);
                    fail++;
                }
            } else {
                fail++;
            }
            if (fail >= 3) {
                if (State.bridgeConnected) {
                    State.bridgeConnected = false;
                    alert("bridge_lost", "监控连接断开", "无法连接电脑端小组件：请确认电脑未休眠、手机与电脑在同一个 Wi‑Fi，且小组件正在运行。");
                    updateOngoing("已断开与电脑端小组件的连接", false);
                }
            }
            long sleep = 1000 - (System.currentTimeMillis() - t0);
            if (sleep > 0) {
                try {
                    Thread.sleep(sleep);
                } catch (InterruptedException e) {
                    break;
                }
            }
        }
        workerAlive = false;
    }

    String httpGet(String urlStr, int timeoutMs) {
        HttpURLConnection conn = null;
        try {
            URL url = new URL(urlStr);
            conn = (HttpURLConnection) url.openConnection();
            conn.setConnectTimeout(timeoutMs);
            conn.setReadTimeout(timeoutMs);
            conn.setUseCaches(false);
            conn.setRequestProperty("Cache-Control", "no-store");
            int code = conn.getResponseCode();
            if (code != 200) return null;
            InputStream in = conn.getInputStream();
            BufferedReader br = new BufferedReader(new InputStreamReader(in, StandardCharsets.UTF_8));
            StringBuilder sb = new StringBuilder();
            char[] buf = new char[4096];
            int n;
            while ((n = br.read(buf)) > 0) sb.append(buf, 0, n);
            br.close();
            return sb.toString();
        } catch (Exception e) {
            return null;
        } finally {
            if (conn != null) conn.disconnect();
        }
    }

    // ---------------- 状态处理 + 告警 ----------------
    void handleState(JSONObject o) throws Exception {
        long serverNow = o.optLong("serverNow", System.currentTimeMillis());
        long localNow = System.currentTimeMillis();
        State.serverOffsetMs = serverNow - localNow;
        State.lastOkAt = localNow;
        State.bridgeConnected = true;

        JSONObject browser = o.optJSONObject("browser");
        boolean browserConnected = browser != null && browser.optBoolean("connected", false);
        JSONObject login = o.optJSONObject("login");
        boolean loginOk = login != null && login.optBoolean("ok", false);
        String loginMsg = login == null ? "" : login.optString("msg", "");

        List<Integer> ths = new ArrayList<Integer>();
        JSONArray thArr = o.optJSONArray("thresholds");
        if (thArr != null) {
            for (int i = 0; i < thArr.length(); i++) ths.add(thArr.optInt(i));
        }
        if (ths.isEmpty()) ths.addAll(State.thresholds);
        Collections.sort(ths); // 升序：[10, 60, 600]
        State.thresholds = ths;

        JSONArray arr = o.optJSONArray("items");
        List<State.Item> items = new ArrayList<State.Item>();
        if (arr != null) {
            for (int i = 0; i < arr.length(); i++) {
                JSONObject it = arr.optJSONObject(i);
                if (it == null) continue;
                State.Item x = new State.Item();
                x.id = it.optString("id", "");
                x.name = it.optString("name", "未知商品");
                x.state = it.optInt("state", 0);
                x.stateText = it.optString("stateText", "");
                if (!it.isNull("price")) x.price = it.optDouble("price", Double.NaN);
                if (!it.isNull("avg30")) x.avg30 = it.optDouble("avg30", Double.NaN);
                if (!it.isNull("deadline")) x.deadline = it.optLong("deadline", 0L);
                x.pinned = it.optBoolean("pinned", false);
                items.add(x);
            }
        }
        State.items = items;
        State.loginOk = loginOk;
        State.loginMsg = loginMsg;
        State.browserConnected = browserConnected;
        long now = localNow + State.serverOffsetMs;

        // ---- 首次快照只建基线，避免启动瞬间通知轰炸 ----
        if (!baselineDone) {
            baselineDone = true;
            prevLoginOk = loginOk;
            prevBrowserOk = browserConnected;
            if (!loginOk) {
                loginRemindAt = now + 300000L;
                alert("login_lost", "⚠ 万宝楼登录已失效", "请到电脑浏览器重新登录万宝楼后再抢！" + (loginMsg.length() > 0 ? "（" + loginMsg + "）" : ""));
            }
            for (State.Item it : items) {
                prevState.put(it.id, it.state);
                if (it.deadline > 0) prevDeadline.put(it.id, it.deadline);
                markBaselineFired(it, now, ths);
            }
            updateOngoing(summary(items, loginOk, browserConnected), true);
            return;
        }

        // ---- 登录态 ----
        if (prevLoginOk == null || loginOk != prevLoginOk.booleanValue()) {
            boolean was = prevLoginOk != null && prevLoginOk.booleanValue();
            prevLoginOk = loginOk;
            if (!loginOk) {
                loginRemindAt = now + 300000L;
                alert("login_lost", "⚠ 万宝楼登录已失效", "请到电脑浏览器重新登录万宝楼后再抢！" + (loginMsg.length() > 0 ? "（" + loginMsg + "）" : ""));
            } else if (was) {
                alert("login_ok", "万宝楼登录已恢复", "登录状态正常，监控继续。");
            }
        } else if (!loginOk && now > loginRemindAt) {
            loginRemindAt = now + 300000L;
            alert("login_lost_again", "⚠ 万宝楼登录仍失效", "请尽快到电脑浏览器重新登录万宝楼！");
        }

        // ---- 浏览器端脚本连接 ----
        if (prevBrowserOk == null || browserConnected != prevBrowserOk.booleanValue()) {
            boolean first = prevBrowserOk == null;
            prevBrowserOk = browserConnected;
            if (!browserConnected && !first) {
                alert("browser_lost", "⚠ 浏览器端监控中断", "电脑上的浏览器脚本未上报数据：请确认万宝楼关注页仍开着。");
            } else if (browserConnected && !first) {
                alert("browser_ok", "浏览器端监控已恢复", "万宝楼关注页数据已恢复上报。");
            }
        }

        // ---- 商品变化 ----
        Set<String> seen = new HashSet<String>();
        for (State.Item it : items) {
            seen.add(it.id);
            Integer prevStObj = prevState.get(it.id);
            Long prevDlObj = prevDeadline.get(it.id);
            long prevDl = prevDlObj == null ? 0L : prevDlObj.longValue();
            String priceTxt = Double.isNaN(it.price) ? "" : String.format("¥%.2f", it.price);

            // 截止时间变动超过 3 秒：重置该商品的提醒
            if (it.deadline > 0 && prevDl > 0 && Math.abs(it.deadline - prevDl) > 3000) {
                for (String k : new ArrayList<String>(fired)) {
                    if (k.startsWith(it.id + ":")) fired.remove(k);
                }
                stage.remove(it.id);
            }
            if (it.deadline > 0) prevDeadline.put(it.id, it.deadline);

            if (prevStObj == null) {
                // 新出现的关注
                prevState.put(it.id, it.state);
                markBaselineFired(it, now, ths);
                if (it.state == 2 || it.state == 3) {
                    String extra = it.deadline > 0 ? "，距开抢 " + fmtRemain(it.deadline - now) : "";
                    alert("new:" + it.id, "新公示：" + it.name, it.name + " " + priceTxt + extra);
                }
                continue;
            }
            int prevSt = prevStObj.intValue();
            prevState.put(it.id, it.state);

            if ((prevSt == 2 || prevSt == 3) && it.state == 5) {
                String key = it.id + ":start";
                if (fired.add(key)) {
                    alert(key, "🔥 开抢！" + it.name, "开抢！" + it.name + " " + priceTxt + " 已进入在售期，快去万宝楼！");
                }
            } else if (prevSt != 6 && it.state == 6 && (prevSt == 2 || prevSt == 3 || prevSt == 5)) {
                alert("sold:" + it.id + ":" + now / 60000, "已被抢走：" + it.name, "已被抢走：" + it.name + " " + priceTxt);
            }
        }
        // 清理已不在列表里的商品状态
        prevState.keySet().retainAll(seen);
        prevDeadline.keySet().retainAll(seen);
        stage.keySet().retainAll(seen);

        // ---- 倒计时阈值 ----
        for (State.Item it : items) {
            if (it.deadline <= 0L) continue;
            if (it.state != 2 && it.state != 3) continue;
            long remain = it.deadline - now;
            String priceTxt = Double.isNaN(it.price) ? "" : String.format("¥%.2f", it.price);
            String skey = it.id + ":start";
            if (remain <= 0) {
                if (fired.add(skey)) {
                    for (Integer th : ths) fired.add(it.id + ":t" + th);
                    if (remain > -30000) {
                        alert(skey, "🔥 开抢！" + it.name, "开抢！" + it.name + " " + priceTxt + " 的公示期已结束，快去万宝楼！");
                    }
                }
                continue;
            }
            Integer cur = null;
            for (Integer th : ths) {
                if (remain <= th.intValue() * 1000L) {
                    cur = th;
                    break;
                }
            }
            if (cur == null) continue;
            String key = it.id + ":t" + cur;
            Integer prevStage = stage.get(it.id);
            if ((prevStage == null || prevStage.intValue() != cur.intValue()) && !fired.contains(key)) {
                String label;
                int c = cur.intValue();
                if (remain >= c * 1000L * 0.85) label = (c < 60) ? (c + "秒") : ((c % 60 == 0) ? (c / 60) + "分钟" : fmtRemain(c * 1000L));
                else label = fmtRemain(remain);
                fired.add(key);
                alert(key, "⏰ 还有" + label + "开抢：" + it.name,
                        it.name + " " + priceTxt + " 还有 " + label + " 开抢！");
            }
            stage.put(it.id, cur);
        }

        updateOngoing(summary(items, loginOk, browserConnected), false);
    }

    void markBaselineFired(State.Item it, long now, List<Integer> ths) {
        if (it.deadline <= 0) return;
        if (it.state != 2 && it.state != 3) return;
        long remain = it.deadline - now;
        if (remain <= 0) {
            fired.add(it.id + ":start");
            for (Integer th : ths) fired.add(it.id + ":t" + th);
            return;
        }
        for (Integer th : ths) {
            if (remain <= th.intValue() * 1000L) {
                fired.add(it.id + ":t" + th);
                stage.put(it.id, th);
            }
        }
    }

    String summary(List<State.Item> items, boolean loginOk, boolean browserOk) {
        long now = System.currentTimeMillis() + State.serverOffsetMs;
        int active = 0;
        long next = Long.MAX_VALUE;
        for (State.Item it : items) {
            if (it.state == 2 || it.state == 3 || it.state == 5) active++;
            if ((it.state == 2 || it.state == 3) && it.deadline > now && it.deadline < next) next = it.deadline;
        }
        String s = (loginOk ? "已登录" : "登录失效") + " · " + (browserOk ? "浏览器在线" : "浏览器离线") + " · 盯盘中 " + active + " 项";
        if (next != Long.MAX_VALUE) s += " · 最近开抢 " + fmtRemain(next - now);
        return s;
    }

    static String fmtRemain(long ms) {
        long s = Math.max(0L, ms / 1000L);
        if (s >= 3600) return (s / 3600) + "小时" + (s % 3600 / 60) + "分";
        if (s >= 60) return (s / 60) + "分" + (s % 60) + "秒";
        return s + "秒";
    }
}