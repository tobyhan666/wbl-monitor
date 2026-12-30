package local.wbl.monitor;

import android.Manifest;
import android.app.Activity;
import android.content.Intent;
import android.content.SharedPreferences;
import android.content.pm.PackageManager;
import android.graphics.Color;
import android.graphics.Typeface;
import android.net.Uri;
import android.os.Build;
import android.os.Bundle;
import android.os.Handler;
import android.os.Looper;
import android.os.PowerManager;
import android.provider.Settings;
import android.text.InputType;
import android.util.TypedValue;
import android.view.View;
import android.view.WindowManager;
import android.widget.Button;
import android.widget.EditText;
import android.widget.LinearLayout;
import android.widget.ScrollView;
import android.widget.TextView;

import java.text.SimpleDateFormat;
import java.util.ArrayList;
import java.util.Calendar;
import java.util.Date;
import java.util.LinkedHashMap;
import java.util.List;
import java.util.Locale;
import java.util.Map;

/** 主界面：配置电脑端地址、启动/查看监控状态与倒计时列表（纯代码 UI，无第三方依赖） */
public class MainActivity extends Activity {
    Handler handler = new Handler(Looper.getMainLooper());
    EditText etUrl;
    TextView tvStatus;
    TextView tvEmpty;
    LinearLayout listBox;
    final LinkedHashMap<String, TextView> rowViews = new LinkedHashMap<String, TextView>();
    String lastSig = "";
    Runnable ticker;

    int dp(int v) {
        return (int) TypedValue.applyDimension(TypedValue.COMPLEX_UNIT_DIP, v, getResources().getDisplayMetrics());
    }

    @Override
    protected void onCreate(Bundle savedInstanceState) {
        super.onCreate(savedInstanceState);
        getWindow().setSoftInputMode(WindowManager.LayoutParams.SOFT_INPUT_ADJUST_PAN);

        LinearLayout root = new LinearLayout(this);
        root.setOrientation(LinearLayout.VERTICAL);
        root.setPadding(dp(16), dp(18), dp(16), dp(10));
        root.setBackgroundColor(Color.parseColor("#F3F5F8"));

        TextView title = new TextView(this);
        title.setText("万宝楼开抢助手");
        title.setTextSize(22);
        title.setTypeface(Typeface.DEFAULT_BOLD);
        title.setTextColor(Color.parseColor("#12151C"));
        root.addView(title);

        TextView desc = new TextView(this);
        desc.setText("先启动电脑上的桌面小组件（会显示「手机看板」完整地址，包含 /b/ 后面的专属标识）；手机与电脑连同一个 Wi‑Fi 后把完整地址填到下面。\n本 App 只做提醒，不代登录、不代下单。");
        desc.setTextSize(12);
        desc.setTextColor(Color.parseColor("#6B7688"));
        desc.setPadding(0, dp(4), 0, dp(12));
        root.addView(desc);

        etUrl = new EditText(this);
        etUrl.setHint("例如 http://192.168.1.23:17873/b/1a2b3c4d5e6f7a8b/");
        etUrl.setInputType(InputType.TYPE_CLASS_TEXT | InputType.TYPE_TEXT_VARIATION_URI);
        etUrl.setSingleLine(true);
        etUrl.setTextSize(15);
        SharedPreferences sp = getSharedPreferences("wbl", MODE_PRIVATE);
        etUrl.setText(sp.getString("url", ""));
        root.addView(etUrl);

        LinearLayout btnRow = new LinearLayout(this);
        btnRow.setOrientation(LinearLayout.HORIZONTAL);
        btnRow.setPadding(0, dp(8), 0, dp(8));

        Button btnSave = new Button(this);
        btnSave.setText("保存并启动监控");
        btnSave.setAllCaps(false);
        btnSave.setOnClickListener(new View.OnClickListener() {
            @Override
            public void onClick(View v) {
                startFromInput();
            }
        });
        LinearLayout.LayoutParams lp1 = new LinearLayout.LayoutParams(0, LinearLayout.LayoutParams.WRAP_CONTENT, 1f);
        btnRow.addView(btnSave, lp1);

        Button btnOpt = new Button(this);
        btnOpt.setText("关闭电池优化");
        btnOpt.setAllCaps(false);
        btnOpt.setOnClickListener(new View.OnClickListener() {
            @Override
            public void onClick(View v) {
                requestIgnoreBattery();
            }
        });
        LinearLayout.LayoutParams lp2 = new LinearLayout.LayoutParams(0, LinearLayout.LayoutParams.WRAP_CONTENT, 1f);
        btnRow.addView(btnOpt, lp2);
        root.addView(btnRow);

        tvStatus = new TextView(this);
        tvStatus.setTextSize(13);
        tvStatus.setTextColor(Color.parseColor("#22303F"));
        tvStatus.setBackgroundColor(Color.parseColor("#E7ECF3"));
        tvStatus.setPadding(dp(10), dp(8), dp(10), dp(8));
        tvStatus.setText("尚未启动监控");
        root.addView(tvStatus);

        TextView section = new TextView(this);
        section.setText("正在公示 / 在售中的关注");
        section.setTextSize(13);
        section.setTextColor(Color.parseColor("#6B7688"));
        section.setPadding(dp(2), dp(12), 0, dp(4));
        root.addView(section);

        ScrollView scroll = new ScrollView(this);
        listBox = new LinearLayout(this);
        listBox.setOrientation(LinearLayout.VERTICAL);
        scroll.addView(listBox);
        root.addView(scroll, new LinearLayout.LayoutParams(LinearLayout.LayoutParams.MATCH_PARENT, 0, 1f));

        tvEmpty = new TextView(this);
        tvEmpty.setText("等待电脑端小组件数据…\n启动监控后这里会显示倒计时。");
        tvEmpty.setTextSize(13);
        tvEmpty.setTextColor(Color.parseColor("#8B96A8"));
        tvEmpty.setPadding(dp(2), dp(10), 0, 0);
        listBox.addView(tvEmpty);

        setContentView(root);

        ticker = new Runnable() {
            @Override
            public void run() {
                try {
                    render();
                } catch (Exception e) {
                    // 忽略界面刷新异常，避免崩溃
                }
                handler.postDelayed(this, 500);
            }
        };

        requestNotifPermissionIfNeeded();
        if (sp.getString("url", "").length() > 0 && !State.serviceRunning) {
            startMonitor(MonitorService.normalizeUrl(sp.getString("url", "")));
        }
    }

    @Override
    protected void onResume() {
        super.onResume();
        handler.post(ticker);
    }

    @Override
    protected void onPause() {
        super.onPause();
        handler.removeCallbacks(ticker);
    }

    void startFromInput() {
        String url = MonitorService.normalizeUrl(etUrl.getText().toString());
        if (url.length() == 0) {
            tvStatus.setText("请先填写电脑端小组件显示的「手机看板」地址");
            return;
        }
        etUrl.setText(url);
        getSharedPreferences("wbl", MODE_PRIVATE).edit().putString("url", url).apply();
        requestNotifPermissionIfNeeded();
        startMonitor(url);
    }

    void startMonitor(String url) {
        Intent it = new Intent(this, MonitorService.class);
        it.setAction(MonitorService.ACTION_START);
        it.putExtra(MonitorService.EXTRA_URL, url);
        if (Build.VERSION.SDK_INT >= 26) startForegroundService(it);
        else startService(it);
        tvStatus.setText("正在启动监控…");
    }

    void requestNotifPermissionIfNeeded() {
        if (Build.VERSION.SDK_INT >= 33) {
            if (checkSelfPermission(Manifest.permission.POST_NOTIFICATIONS) != PackageManager.PERMISSION_GRANTED) {
                requestPermissions(new String[]{Manifest.permission.POST_NOTIFICATIONS}, 100);
            }
        }
    }

    void requestIgnoreBattery() {
        try {
            PowerManager pm = (PowerManager) getSystemService(POWER_SERVICE);
            if (pm != null && pm.isIgnoringBatteryOptimizations(getPackageName())) {
                tvStatus.setText("已关闭电池优化（本 App 已加入白名单）");
                return;
            }
            Intent it = new Intent(Settings.ACTION_REQUEST_IGNORE_BATTERY_OPTIMIZATIONS);
            it.setData(Uri.parse("package:" + getPackageName()));
            startActivity(it);
        } catch (Exception e) {
            try {
                startActivity(new Intent(Settings.ACTION_IGNORE_BATTERY_OPTIMIZATION_SETTINGS));
            } catch (Exception e2) {
                // 忽略
            }
        }
    }

    void render() {
        StringBuilder sb = new StringBuilder();
        if (!State.serviceRunning) {
            sb.append("尚未启动监控：点击「保存并启动监控」");
        } else {
            sb.append("电脑端小组件：").append(State.bridgeConnected ? "已连接" : "未连接");
            sb.append(" ｜ 浏览器端：").append(State.browserConnected ? "在线" : "离线");
            sb.append("\n登录状态：").append(State.loginOk ? "正常" : "⚠ 已失效，请到电脑浏览器重新登录");
            if (!State.loginOk && State.loginMsg.length() > 0) sb.append("（").append(State.loginMsg).append("）");
            if (State.bridgeConnected && !State.browserConnected) sb.append("\n⚠ 浏览器端脚本未上报：请确认电脑上万宝楼关注页仍开着");
            if (!State.bridgeConnected) sb.append("\n无法连接电脑端：请确认电脑未休眠、与手机在同一 Wi‑Fi");
        }
        tvStatus.setText(sb.toString());
        tvStatus.setTextColor(State.serviceRunning && (!State.loginOk || !State.bridgeConnected || !State.browserConnected)
                ? Color.parseColor("#B3261E") : Color.parseColor("#22303F"));

        List<State.Item> items = State.items;
        List<State.Item> active = new ArrayList<State.Item>();
        List<State.Item> others = new ArrayList<State.Item>();
        if (items != null) {
            for (State.Item it : items) {
                if (it.state == 2 || it.state == 3 || it.state == 5) active.add(it);
                else others.add(it);
            }
        }
        List<State.Item> all = new ArrayList<State.Item>();
        all.addAll(active);
        all.addAll(others);
        StringBuilder sigB = new StringBuilder();
        for (State.Item it : all) sigB.append(it.id).append('|').append(it.state).append('|').append(it.deadline).append(';');
        String sig = sigB.toString();
        if (!sig.equals(lastSig)) {
            lastSig = sig;
            rowViews.clear();
            listBox.removeAllViews();
            if (all.isEmpty()) {
                listBox.addView(tvEmpty);
            } else {
                for (State.Item it : active) {
                    addRowView(it);
                }
                if (!others.isEmpty()) {
                    TextView sep = new TextView(this);
                    sep.setText("已售出 / 已下架（" + others.size() + "）");
                    sep.setTextSize(12);
                    sep.setTextColor(Color.parseColor("#8B96A8"));
                    LinearLayout.LayoutParams slp = new LinearLayout.LayoutParams(
                            LinearLayout.LayoutParams.MATCH_PARENT, LinearLayout.LayoutParams.WRAP_CONTENT);
                    slp.setMargins(0, dp(6), 0, dp(6));
                    listBox.addView(sep, slp);
                    for (State.Item it : others) {
                        addRowView(it);
                    }
                }
            }
        }

        long now = System.currentTimeMillis() + State.serverOffsetMs;
        for (State.Item it : active) {
            TextView tv = rowViews.get(it.id);
            if (tv == null) continue;
            String price = Double.isNaN(it.price) ? "" : String.format("  ¥%.2f", it.price);
            String cd;
            int color = Color.parseColor("#12151C");
            int bg = Color.parseColor("#FFFFFF");
            if (it.state == 5) {
                cd = "在售中 · 可购买！";
                color = Color.parseColor("#D93025");
                bg = Color.parseColor("#FDECEA");
            } else if (it.deadline > 0) {
                long remain = it.deadline - now;
                if (remain <= 0) {
                    cd = "开抢！公示已结束";
                    color = Color.parseColor("#D93025");
                    bg = Color.parseColor("#FDECEA");
                } else {
                    cd = fmtCd(remain);
                    if (remain <= 10000) {
                        color = Color.parseColor("#D93025");
                        bg = Color.parseColor("#FDECEA");
                    } else if (remain <= 60000) {
                        color = Color.parseColor("#C25E00");
                        bg = Color.parseColor("#FFF3E0");
                    } else if (remain <= 600000) {
                        color = Color.parseColor("#8A6D00");
                        bg = Color.parseColor("#FFF8DB");
                    }
                }
            } else {
                cd = "--:--:--";
            }
            String statusLine;
            if (it.state == 5) {
                statusLine = it.stateText.length() > 0 ? it.stateText : "在售中";
            } else if (it.deadline > 0) {
                statusLine = fmtClock(it.deadline, now) + " 开抢";
                if (it.stateText.length() > 0) statusLine += " · " + it.stateText;
            } else {
                statusLine = it.stateText;
            }
            tv.setTextColor(color);
            tv.setBackgroundColor(bg);
            tv.setText(it.name + price + "\n" + cd + "　" + statusLine + (it.pinned ? " · 置顶" : ""));
        }
        for (State.Item it : others) {
            TextView tv = rowViews.get(it.id);
            if (tv == null) continue;
            String price = Double.isNaN(it.price) ? "" : String.format("  ¥%.2f", it.price);
            tv.setTextColor(Color.parseColor("#8B96A8"));
            tv.setBackgroundColor(Color.parseColor("#F2F4F7"));
            tv.setText(it.name + price + "\n" + (it.stateText.length() > 0 ? it.stateText : "已结束"));
        }
    }

    void addRowView(State.Item it) {
        TextView tv = new TextView(this);
        tv.setTextSize(15);
        tv.setTextColor(Color.parseColor("#12151C"));
        tv.setBackgroundColor(Color.parseColor("#FFFFFF"));
        tv.setPadding(dp(12), dp(10), dp(12), dp(10));
        LinearLayout.LayoutParams lp = new LinearLayout.LayoutParams(
                LinearLayout.LayoutParams.MATCH_PARENT, LinearLayout.LayoutParams.WRAP_CONTENT);
        lp.setMargins(0, 0, 0, dp(8));
        listBox.addView(tv, lp);
        rowViews.put(it.id, tv);
    }

    static String fmtClock(long deadline, long now) {
        if (deadline <= 0) return "";
        Calendar d = Calendar.getInstance(); d.setTimeInMillis(deadline);
        Calendar n = Calendar.getInstance(); n.setTimeInMillis(now);
        String hm = new SimpleDateFormat("HH:mm:ss", Locale.getDefault()).format(new Date(deadline));
        boolean sameDay = d.get(Calendar.YEAR) == n.get(Calendar.YEAR) && d.get(Calendar.DAY_OF_YEAR) == n.get(Calendar.DAY_OF_YEAR);
        if (sameDay) return hm;
        Calendar t = Calendar.getInstance(); t.setTimeInMillis(now); t.add(Calendar.DAY_OF_YEAR, 1);
        boolean tomorrow = d.get(Calendar.YEAR) == t.get(Calendar.YEAR) && d.get(Calendar.DAY_OF_YEAR) == t.get(Calendar.DAY_OF_YEAR);
        if (tomorrow) return "明天 " + hm;
        return new SimpleDateFormat("MM-dd HH:mm", Locale.getDefault()).format(new Date(deadline));
    }

    static String fmtCd(long ms) {
        if (ms <= 0) return "开抢！";
        long s = ms / 1000L;
        long h = s / 3600, m = s % 3600 / 60, ss = s % 60;
        if (h > 0) return String.format("%02d:%02d:%02d", h, m, ss);
        return String.format("%02d:%02d", m, ss);
    }
}