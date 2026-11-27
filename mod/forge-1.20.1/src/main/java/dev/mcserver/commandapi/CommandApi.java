package dev.mcserver.commandapi;

import com.google.gson.JsonArray;
import com.google.gson.JsonObject;
import com.google.gson.JsonParser;
import com.mojang.brigadier.ParseResults;
import io.netty.bootstrap.ServerBootstrap;
import io.netty.channel.Channel;
import io.netty.channel.ChannelFutureListener;
import io.netty.channel.ChannelHandlerContext;
import io.netty.channel.ChannelInitializer;
import io.netty.channel.ChannelOption;
import io.netty.channel.SimpleChannelInboundHandler;
import io.netty.channel.WriteBufferWaterMark;
import io.netty.channel.group.ChannelGroup;
import io.netty.channel.group.DefaultChannelGroup;
import io.netty.channel.nio.NioEventLoopGroup;
import io.netty.channel.socket.SocketChannel;
import io.netty.channel.socket.nio.NioServerSocketChannel;
import io.netty.handler.codec.http.DefaultFullHttpResponse;
import io.netty.handler.codec.http.FullHttpRequest;
import io.netty.handler.codec.http.HttpObjectAggregator;
import io.netty.handler.codec.http.HttpResponseStatus;
import io.netty.handler.codec.http.HttpServerCodec;
import io.netty.handler.codec.http.HttpVersion;
import io.netty.handler.codec.http.websocketx.TextWebSocketFrame;
import io.netty.handler.codec.http.websocketx.WebSocketServerProtocolHandler;
import io.netty.util.concurrent.GlobalEventExecutor;
import java.net.InetSocketAddress;
import java.nio.charset.StandardCharsets;
import java.security.MessageDigest;
import java.util.UUID;
import java.util.concurrent.atomic.AtomicInteger;
import java.util.concurrent.atomic.AtomicBoolean;
import java.util.concurrent.TimeUnit;
import net.minecraft.commands.CommandSource;
import net.minecraft.commands.CommandSourceStack;
import net.minecraft.network.chat.Component;
import net.minecraft.server.MinecraftServer;
import net.minecraft.SharedConstants;
import net.minecraft.server.level.ServerPlayer;
import net.minecraftforge.eventbus.api.SubscribeEvent;
import net.minecraftforge.fml.common.Mod;
import net.minecraftforge.fml.ModList;
import net.minecraftforge.common.MinecraftForge;
import net.minecraftforge.event.server.ServerStartedEvent;
import net.minecraftforge.event.server.ServerStoppingEvent;
import net.minecraftforge.event.entity.player.PlayerEvent;
import net.minecraftforge.event.TickEvent;
import org.slf4j.Logger;
import com.mojang.logging.LogUtils;

@Mod(CommandApi.MOD_ID)
public final class CommandApi {
    public static final String MOD_ID = "command_api";
    private static final Logger LOGGER = LogUtils.getLogger();
    private final ChannelGroup clients = new DefaultChannelGroup(GlobalEventExecutor.INSTANCE);
    private final String bootId = UUID.randomUUID().toString();
    private NioEventLoopGroup boss;
    private NioEventLoopGroup workers;
    private Channel serverChannel;
    private volatile String snapshot = "{}";
    private volatile MinecraftServer minecraft;
    private final AtomicInteger pending = new AtomicInteger();
    private volatile boolean shuttingDown;
    private long activityVersion;
    private long idleSince;
    private boolean activityDirty;
    private long lastSampleNanos;
    private int lastSampleTick;
    private final long startedNanos = System.nanoTime();
    private long manualDeadline;
    private ChannelHandlerContext manualContext;
    private String manualId;

    public CommandApi() {
        MinecraftForge.EVENT_BUS.register(this);
    }

    @SubscribeEvent
    public void started(ServerStartedEvent event) {
        minecraft = event.getServer();
        if (!minecraft.isDedicatedServer()) return;
        String token = System.getenv("COMMAND_API_TOKEN");
        if (token == null || token.isBlank()) {
            LOGGER.error("COMMAND_API_TOKEN is required; management WebSocket is disabled");
            return;
        }
        int port = Integer.parseInt(System.getenv().getOrDefault("COMMAND_API_PORT", "8766"));
        boss = new NioEventLoopGroup(1);
        workers = new NioEventLoopGroup(1);
        try {
            serverChannel = new ServerBootstrap().group(boss, workers)
                .channel(NioServerSocketChannel.class).childOption(ChannelOption.TCP_NODELAY, true)
                .childOption(ChannelOption.WRITE_BUFFER_WATER_MARK, new WriteBufferWaterMark(32768, 65536))
                .childHandler(new ChannelInitializer<SocketChannel>() {
                    @Override protected void initChannel(SocketChannel ch) {
                        ch.pipeline().addLast(new HttpServerCodec(), new HttpObjectAggregator(8192), new AuthHandler(token),
                            new WebSocketServerProtocolHandler("/ws", null, true, 65536), new SocketHandler());
                    }
                }).bind(new InetSocketAddress("0.0.0.0", port)).sync().channel();
            update(event.getServer());
            LOGGER.info("Management WebSocket listening on port {}", port);
        } catch (InterruptedException e) {
            Thread.currentThread().interrupt();
            stopNetwork();
            throw new IllegalStateException("Unable to start management WebSocket", e);
        } catch (RuntimeException e) {
            stopNetwork();
            throw e;
        }
    }

    @SubscribeEvent
    public void tick(TickEvent.ServerTickEvent event) {
        if (event.phase != TickEvent.Phase.END || serverChannel == null) return;
        if (manualDeadline != 0 && System.nanoTime() >= manualDeadline) {
            ChannelHandlerContext ctx = manualContext;
            String id = manualId;
            manualDeadline = 0;
            manualContext = null;
            manualId = null;
            if (ctx.channel().isActive()) {
                shuttingDown = true;
                ctx.writeAndFlush(new TextWebSocketFrame(response(id).toString())).addListener(result -> event.getServer().execute(() -> {
                    if (result.isSuccess()) event.getServer().halt(false);
                    else shuttingDown = false;
                }));
            }
        }
        if (serverChannel != null && (activityDirty || event.getServer().getTickCount() % 100 == 0)) {
            activityDirty = false;
            update(event.getServer());
        }
    }

    private void update(MinecraftServer server) {
        if (server.getPlayerCount() > 0) idleSince = 0;
        else if (idleSince == 0) idleSince = System.nanoTime();
        JsonObject data = new JsonObject();
        data.addProperty("type", "status");
        data.addProperty("boot_id", bootId);
        data.addProperty("minecraft", "ready");
        data.addProperty("minecraft_version", SharedConstants.getCurrentVersion().getName());
        data.addProperty("forge_version", ModList.get().getModContainerById("forge").orElseThrow().getModInfo().getVersion().toString());
        data.addProperty("mod_version", ModList.get().getModContainerById(MOD_ID).orElseThrow().getModInfo().getVersion().toString());
        data.addProperty("online", server.getPlayerCount());
        data.addProperty("max_players", server.getMaxPlayers());
        data.addProperty("activity_version", activityVersion);
        long now = System.nanoTime();
        data.addProperty("uptime_seconds", (now - startedNanos) / 1_000_000_000L);
        data.addProperty("mspt", Math.round(server.getAverageTickTime() * 100.0) / 100.0);
        if (lastSampleNanos != 0 && now > lastSampleNanos) {
            data.addProperty("tps", Math.round((server.getTickCount() - lastSampleTick) * 100_000_000_000.0 / (now - lastSampleNanos)) / 100.0);
        }
        lastSampleNanos = now;
        lastSampleTick = server.getTickCount();
        Runtime runtime = Runtime.getRuntime();
        data.addProperty("memory_used", runtime.totalMemory() - runtime.freeMemory());
        data.addProperty("memory_max", runtime.maxMemory());
        JsonArray players = new JsonArray();
        for (ServerPlayer player : server.getPlayerList().getPlayers()) {
            JsonObject entry = new JsonObject();
            entry.addProperty("name", player.getGameProfile().getName());
            entry.addProperty("uuid", player.getUUID().toString());
            players.add(entry);
        }
        data.add("players", players);
        String next = data.toString();
        if (!next.equals(snapshot)) {
            snapshot = next;
            for (Channel client : clients) {
                if (client.isWritable()) client.writeAndFlush(new TextWebSocketFrame(next));
                else client.close();
            }
        }
    }

    @SubscribeEvent
    public void playerJoined(PlayerEvent.PlayerLoggedInEvent event) {
        activityVersion++;
        idleSince = 0;
        activityDirty = true;
        if (shuttingDown && event.getEntity() instanceof ServerPlayer player) {
            player.connection.disconnect(Component.literal("Server is shutting down"));
        }
    }

    @SubscribeEvent
    public void playerLeft(PlayerEvent.PlayerLoggedOutEvent event) {
        activityVersion++;
        idleSince = 0;
        activityDirty = true;
    }

    @SubscribeEvent
    public void stopping(ServerStoppingEvent event) { minecraft = null; stopNetwork(); }

    private void stopNetwork() {
        clients.close();
        if (serverChannel != null) serverChannel.close();
        if (workers != null) workers.shutdownGracefully();
        if (boss != null) boss.shutdownGracefully();
    }

    private static final class AuthHandler extends SimpleChannelInboundHandler<FullHttpRequest> {
        private final byte[] expected;
        AuthHandler(String token) { expected = ("Bearer " + token).getBytes(StandardCharsets.UTF_8); }
        @Override protected void channelRead0(ChannelHandlerContext ctx, FullHttpRequest request) {
            String header = request.headers().get("Authorization", "");
            if (!MessageDigest.isEqual(expected, header.getBytes(StandardCharsets.UTF_8))) {
                ctx.writeAndFlush(new DefaultFullHttpResponse(HttpVersion.HTTP_1_1, HttpResponseStatus.UNAUTHORIZED)).addListener(ChannelFutureListener.CLOSE);
                return;
            }
            ctx.pipeline().remove(this);
            ctx.fireChannelRead(request.retain());
        }
    }

    private final class SocketHandler extends SimpleChannelInboundHandler<TextWebSocketFrame> {
        @Override public void userEventTriggered(ChannelHandlerContext ctx, Object event) throws Exception {
            if (event instanceof WebSocketServerProtocolHandler.HandshakeComplete) {
                if (clients.size() >= 8) { ctx.close(); return; }
                clients.add(ctx.channel());
                ctx.writeAndFlush(new TextWebSocketFrame(snapshot));
            }
            super.userEventTriggered(ctx, event);
        }
        @Override protected void channelRead0(ChannelHandlerContext ctx, TextWebSocketFrame frame) {
            JsonObject request;
            try {
                request = JsonParser.parseString(frame.text()).getAsJsonObject();
                if (!request.has("id") || !request.has("type")) throw new IllegalArgumentException();
                String id = request.get("id").getAsString();
                String type = request.get("type").getAsString();
                String input = request.has("input") ? request.get("input").getAsString() : "";
                int cursor = request.has("cursor") ? request.get("cursor").getAsInt() : input.length();
                if (id.length() > 128 || input.length() > 4096 || cursor < 0 || cursor > input.length() || !(type.equals("command") || type.equals("completion") || type.equals("shutdown") || type.equals("shutdown_manual"))) throw new IllegalArgumentException();
                if (type.equals("shutdown") && (!request.has("boot_id") || !request.has("activity_version") || !request.has("min_idle_seconds") || !request.has("expires_at_ms"))) throw new IllegalArgumentException();
                MinecraftServer server = minecraft;
                if (server == null || pending.incrementAndGet() > 64) {
                    if (server != null) pending.decrementAndGet();
                    respondError(ctx, id, "server unavailable or busy");
                    return;
                }
                server.execute(() -> handleRequest(ctx, server, id, type, input, cursor, request));
            } catch (RuntimeException e) {
                ctx.close();
            }
        }
    }

    private void handleRequest(ChannelHandlerContext ctx, MinecraftServer server, String id, String type, String input, int cursor, JsonObject request) {
        try {
            if (type.equals("shutdown_manual")) {
                if (shuttingDown || manualDeadline != 0) {
                    respondError(ctx, id, "Shutdown already in progress");
                } else {
                    int delay = server.getPlayerCount() > 0 ? 60 : 0;
                    if (delay > 0) server.getPlayerList().broadcastSystemMessage(Component.literal("服务器将在 60 秒后关闭，请安全退出。"), false);
                    manualContext = ctx;
                    manualId = id;
                    manualDeadline = System.nanoTime() + delay * 1_000_000_000L;
                }
                pending.decrementAndGet();
                return;
            }
            if (type.equals("shutdown")) {
                long minimum = request.get("min_idle_seconds").getAsLong();
                long now = System.currentTimeMillis();
                long expiry = request.get("expires_at_ms").getAsLong();
                if (expiry <= now || expiry > now + 15000) {
                    respondError(ctx, id, "Shutdown request expired");
                } else if (shuttingDown || manualDeadline != 0 || minimum < 1 || minimum > 86400 || !bootId.equals(request.get("boot_id").getAsString()) || activityVersion != request.get("activity_version").getAsLong() || server.getPlayerCount() != 0 || idleSince == 0 || System.nanoTime() - idleSince < minimum * 1_000_000_000L) {
                    respondError(ctx, id, "Shutdown conditions changed");
                } else {
                    shuttingDown = true;
                    ctx.writeAndFlush(new TextWebSocketFrame(response(id).toString())).addListener(result -> server.execute(() -> {
                        if (result.isSuccess()) server.halt(false);
                        else shuttingDown = false;
                    }));
                }
                pending.decrementAndGet();
                return;
            }
            JsonArray output = new JsonArray();
            AtomicBoolean completed = new AtomicBoolean();
            CommandSource receiver = new CommandSource() {
                public void sendSystemMessage(Component message) {
                    String text = message.getString();
                    synchronized (output) {
                        if (completed.get()) LOGGER.info("[Web command {}] {}", id, text);
                        else if (output.size() < 64) {
                            output.add(text.length() <= 256 ? text : text.substring(0, 256) + "… [truncated]");
                            if (text.length() > 256) LOGGER.info("[Web command {}] {}", id, text);
                            if (output.size() == 64) output.add("[Further output truncated; inspect server logs]");
                        } else LOGGER.info("[Web command {}] {}", id, text);
                    }
                }
                public boolean acceptsSuccess() { return true; }
                public boolean acceptsFailure() { return true; }
                public boolean shouldInformAdmins() { return true; }
            };
            CommandSourceStack source = server.createCommandSourceStack().withSource(receiver).withPermission(4);
            if (type.equals("command")) {
                server.getCommands().performPrefixedCommand(source, input);
                JsonObject response = response(id);
                synchronized (output) {
                    completed.set(true);
                    response.add("output", output);
                }
                ctx.writeAndFlush(new TextWebSocketFrame(response.toString()));
                pending.decrementAndGet();
            } else {
                int offset = input.startsWith("/") ? 1 : 0;
                String command = input.substring(offset);
                ParseResults<CommandSourceStack> parsed = server.getCommands().getDispatcher().parse(command, source);
                server.getCommands().getDispatcher().getCompletionSuggestions(parsed, Math.max(0, cursor - offset)).orTimeout(5, TimeUnit.SECONDS).whenComplete((suggestions, error) -> {
                    try {
                        if (error != null) { respondError(ctx, id, "completion failed"); return; }
                        JsonObject response = response(id);
                        JsonArray entries = new JsonArray();
                        suggestions.getList().stream().limit(100).forEach(suggestion -> {
                            if (suggestion.getText().length() > 512) return;
                            JsonObject entry = new JsonObject();
                            entry.addProperty("text", suggestion.getText());
                            entry.addProperty("start", suggestion.getRange().getStart() + offset);
                            entry.addProperty("end", suggestion.getRange().getEnd() + offset);
                            if (suggestion.getTooltip() != null) {
                                String tooltip = suggestion.getTooltip().getString();
                                entry.addProperty("tooltip", tooltip.length() <= 512 ? tooltip : tooltip.substring(0, 512));
                            }
                            entries.add(entry);
                        });
                        response.add("suggestions", entries);
                        ctx.writeAndFlush(new TextWebSocketFrame(response.toString()));
                    } finally { pending.decrementAndGet(); }
                });
            }
        } catch (RuntimeException e) {
            pending.decrementAndGet();
            LOGGER.error("Management request failed", e);
            respondError(ctx, id, "request failed");
        }
    }

    private static JsonObject response(String id) {
        JsonObject response = new JsonObject();
        response.addProperty("type", "response");
        response.addProperty("id", id);
        return response;
    }

    private static void respondError(ChannelHandlerContext ctx, String id, String error) {
        JsonObject response = response(id);
        response.addProperty("error", error);
        ctx.writeAndFlush(new TextWebSocketFrame(response.toString()));
    }
}
