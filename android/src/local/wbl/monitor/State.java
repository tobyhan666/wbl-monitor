package local.wbl.monitor;

import java.util.ArrayList;
import java.util.Arrays;
import java.util.List;

/** 进程内共享的最新监控状态（由 MonitorService 写入，MainActivity 读取） */
public class State {
    public static class Item {
        public String id = "";
        public String name = "";
        public String stateText = "";
        public double price = Double.NaN;
        public double avg30 = Double.NaN;
        public int state = 0;
        public long deadline = 0L;   // 开抢截止时间（epoch ms），0 表示无倒计时
        public boolean pinned = false;
    }

    public static volatile List<Item> items = new ArrayList<Item>();
    public static volatile boolean bridgeConnected = false;
    public static volatile boolean browserConnected = false;
    public static volatile boolean loginOk = false;
    public static volatile String loginMsg = "";
    public static volatile long serverOffsetMs = 0L;
    public static volatile long lastOkAt = 0L;
    public static volatile List<Integer> thresholds = new ArrayList<Integer>(Arrays.asList(600, 60, 10));
    public static volatile boolean serviceRunning = false;
    public static volatile String baseUrl = "";
}