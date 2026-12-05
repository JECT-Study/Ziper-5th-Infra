import { env, exports } from "cloudflare:workers";
import { abortAllDurableObjects, reset, runDurableObjectAlarm, runInDurableObject } from "cloudflare:test";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { resetHomeDecisionCache } from "../src/index";
import { getHomeCircuit, HOME_CIRCUIT_LOCATION_HINT, HOME_CIRCUIT_NAME } from "../src/circuit";
import type { HomeCircuit } from "../src/circuit";
import { initialState, POLICY, stateSchema } from "../src/policy";
import type { CircuitState } from "../src/policy";

const outbound = vi.fn<typeof fetch>();
beforeEach(() => {
  outbound.mockReset().mockImplementation(() => { throw new Error("Unexpected outbound request"); });
  vi.stubGlobal("fetch", outbound);
});
afterEach(async () => { vi.unstubAllGlobals(); vi.restoreAllMocks(); resetHomeDecisionCache(); await reset(); });

const circuit = () => getHomeCircuit(env);
async function seed(value: CircuitState): Promise<void> {
  await runInDurableObject(circuit(), async (_instance, ctx) => {
    ctx.storage.sql.exec("UPDATE circuit SET state=? WHERE id=1", JSON.stringify(value));
    await ctx.storage.setAlarm(Date.now() + 60_000);
  });
}
async function read(): Promise<CircuitState> {
  return runInDurableObject(circuit(), (_instance, ctx) => {
    const row = ctx.storage.sql.exec<{ state: string }>("SELECT state FROM circuit WHERE id=1").one();
    return stateSchema.parse(JSON.parse(row.state));
  });
}

describe("Worker and SQLite Durable Object", () => {
  it("CLOSED에서_본문과사용자JWT를_홈서버에한번만전달한다", async () => {
    await seed(initialState(Date.now()));
    outbound.mockImplementationOnce(async input => {
      const request = new Request(input);
      expect(request.url).toBe("https://home.example.test/items?x=1");
      expect(request.method).toBe("POST");
      expect(await request.text()).toBe("payload");
      expect(request.headers.get("Authorization")).toBe("Bearer user-jwt");
      expect(request.headers.get("CF-Access-Client-Secret")).toBe("test-secret");
      expect(request.headers.get("X-Serverless-Authorization")).toBeNull();
      expect(request.headers.get("X-Forwarded-Host")).toBe("api.example.test");
      return new Response("created", { status: 201 });
    });
    const response = await exports.default.fetch("https://api.example.test/items?x=1", {
      method: "POST", body: "payload", headers: { Authorization: "Bearer user-jwt", "CF-Access-Client-Secret": "attacker", "X-Serverless-Authorization": "attacker" }
    });
    expect(response.status).toBe(201);
    expect(await response.text()).toBe("created");
    expect(response.headers.get("Cache-Control")).toBe("no-store");
    expect(outbound).toHaveBeenCalledTimes(1);
  });

  it("Access세션쿠키는_공개응답과_upstream요청에서제거하고_앱쿠키는보존한다", async () => {
    await seed(initialState(Date.now()));
    outbound.mockImplementationOnce(input => {
      const request = new Request(input);
      expect(request.headers.get("Cookie")).toBe("app=1");
      const headers = new Headers();
      headers.append("Set-Cookie", "CF_Authorization=access-session; Path=/; Secure");
      headers.append("Set-Cookie", "app=2; Path=/; HttpOnly");
      return Promise.resolve(new Response("ok", { headers }));
    });
    const response = await exports.default.fetch("https://api.example.test/readyz", {
      headers: { Cookie: "CF_Authorization=replayed; app=1; cf_appsession=x" }
    });
    expect(response.headers.getSetCookie()).toEqual(["app=2; Path=/; HttpOnly"]);
    expect(response.headers.get("Set-Cookie") ?? "").not.toContain("access-session");
  });

  it("OPEN이나HALFOPEN이면_사용자통신을_홈서버에보내지않는다", async () => {
    for (const mode of [{ kind: "OPEN", retryAt: Date.now() + 120_000 }, { kind: "HALF_OPEN", successes: 1 }] satisfies CircuitState["mode"][]) {
      await seed({ ...initialState(Date.now()), mode });
      const response = await exports.default.fetch("https://api.example.test/items");
      expect(response.status).toBe(503);
      expect(await response.json()).toEqual({ status: "unavailable" });
    }
    expect(outbound).not.toHaveBeenCalled();
  });

  it("네트워크오류시_쓰기를_다른오리진으로재전송하지않는다", async () => {
    await seed(initialState(Date.now()));
    outbound.mockRejectedValueOnce(new Error("private upstream failure"));
    const response = await exports.default.fetch("https://api.example.test/items", { method: "POST", body: "write" });
    expect(response.status).toBe(503);
    expect(await response.text()).not.toContain("private upstream failure");
    expect(outbound).toHaveBeenCalledTimes(1);
  });

  it("알람이재시도되면_실제SQLite에_한표본만저장한다", async () => {
    await seed(initialState(Date.now()));
    outbound.mockImplementationOnce(() => Promise.resolve(Response.json({ status: "UP" })));
    expect(await runDurableObjectAlarm(circuit())).toBe(true);
    expect(await runDurableObjectAlarm(circuit())).toBe(true);
    expect((await read()).samples).toHaveLength(1);
    expect(outbound).toHaveBeenCalledTimes(1);
    await runInDurableObject(circuit(), async (_instance, ctx) => { expect(await ctx.storage.getAlarm()).not.toBeNull(); });
  });

  it("DO가재시작되면_OPEN상태와_다음알람을복원한다", async () => {
    const state: CircuitState = { ...initialState(Date.now()), mode: { kind: "OPEN", retryAt: Date.now() + 120_000 } };
    await seed(state);
    await abortAllDurableObjects();
    expect(await circuit().decide()).toEqual({ target: "unavailable" });
    expect(await read()).toEqual(state);
    await runInDurableObject(circuit(), async (_instance, ctx) => { expect(await ctx.storage.getAlarm()).not.toBeNull(); });
  });

  it("표본이오래되면_동시요청모두_홈서버우회를차단한다", async () => {
    await seed(initialState(Date.now() - POLICY.staleAfterMs - 1000));
    const responses = await Promise.all(Array.from({ length: 12 }, () => exports.default.fetch("https://api.example.test/items")));
    expect(responses.every(r => r.status === 503)).toBe(true);
    expect((await read()).mode.kind).toBe("OPEN");
    expect((await read()).generation).toBe(1);
    expect(outbound).not.toHaveBeenCalled();
  });

  it("홈서버가리다이렉트하면_헬스체크를_실패로기록한다", async () => {
    await seed(initialState(Date.now()));
    outbound.mockImplementationOnce(() => Promise.resolve(new Response(null, { status: 302, headers: { Location: "https://login.example.test" } })));
    await runDurableObjectAlarm(circuit());
    expect((await read()).samples[0]?.healthy).toBe(false);
  });

  it("외부호스트처럼생긴경로가와도_설정한홈서버만_호출한다", async () => {
    await seed(initialState(Date.now()));
    outbound.mockImplementationOnce(input => {
      expect(new Request(input).url).toBe("https://home.example.test//evil.example/items");
      return Promise.resolve(new Response("safe"));
    });
    const response = await exports.default.fetch("https://api.example.test//evil.example/items");
    expect(await response.text()).toBe("safe");
    expect(outbound).toHaveBeenCalledTimes(1);
  });

  it("동시사용자천명이실패해도_윈도우에는_전용검사한건만쌓인다", async () => {
    await seed(initialState(Date.now()));
    outbound.mockImplementation(() => Promise.resolve(new Response(null, { status: 503 })));
    const responses = await Promise.all(Array.from({ length: 1000 }, () => exports.default.fetch("https://api.example.test/items")));
    expect(responses.every(r => r.status === 503)).toBe(true);
    expect((await read()).samples).toEqual([]);
    expect((await read()).mode.kind).toBe("CLOSED");
    await runDurableObjectAlarm(circuit());
    await runDurableObjectAlarm(circuit());
    expect((await read()).samples).toHaveLength(1);
    expect((await read()).samples[0]?.healthy).toBe(false);
    expect(outbound).toHaveBeenCalledTimes(1001);
  });
  it("requires a separate operations token and never reveals identity credentials", async () => {
    await seed(initialState(Date.now()));
    const before = await read();
    expect((await exports.default.fetch("https://api.example.test/_ops/circuit")).status).toBe(404);
    const response = await exports.default.fetch("https://api.example.test/_ops/circuit", { headers: { Authorization: "Bearer ops-fixture-secret-token-32-bytes-long" } });
    expect(response.status).toBe(200);
    const body = await response.text();
    expect(body).toContain('"reason":"home"');
    expect(body).not.toContain("test-secret");
    expect(body).not.toContain("identity_token");
    expect(await read()).toEqual(before);
    expect(outbound).not.toHaveBeenCalled();
  });

  it("추가공개도메인은_홈서버로전달하고_미등록도메인과_추가도메인ops경로는_404로차단한다", async () => {
    await seed(initialState(Date.now()));
    outbound.mockImplementationOnce(input => {
      const request = new Request(input);
      expect(request.url).toBe("https://home.example.test/readyz");
      expect(request.headers.get("X-Forwarded-Host")).toBe("extra.example.org");
      expect(request.headers.get("X-Forwarded-Proto")).toBe("https");
      expect(request.headers.get("CF-Access-Client-Secret")).toBe("test-secret");
      return Promise.resolve(Response.json({ status: "UP" }));
    });
    const allowed = await exports.default.fetch("https://extra.example.org/readyz");
    expect(allowed.status).toBe(200);
    expect(await allowed.json()).toEqual({ status: "UP" });
    expect((await exports.default.fetch("https://unknown.example.org/readyz")).status).toBe(404);
    expect((await exports.default.fetch("https://extra.example.org/_ops/circuit", {
      headers: { Authorization: "Bearer ops-fixture-secret-token-32-bytes-long" }
    })).status).toBe(404);
    expect(outbound).toHaveBeenCalledTimes(1);
  });

  it("응답에_DO와_upstream_소요시간을_ServerTiming으로_기록하고_기존헤더를보존한다", async () => {
    await seed(initialState(Date.now()));
    outbound.mockImplementationOnce(() => Promise.resolve(new Response("ok", {
      headers: { "Server-Timing": "app;dur=3" }
    })));
    const response = await exports.default.fetch("https://api.example.test/livez");
    expect(response.status).toBe(200);
    const serverTiming = response.headers.get("Server-Timing") ?? "";
    expect(serverTiming).toContain("app;dur=3");
    expect(serverTiming).toMatch(/do;dur=\d+, origin;dur=\d+/);
    expect(serverTiming).not.toContain("home.example.test");
    expect(serverTiming).not.toContain("test-secret");
  });

  it("활성회로DO를_ziper-home-v2와_apac-ne힌트로_조회한다", () => {
    const stub = {} as DurableObjectStub<HomeCircuit>;
    const getByName = vi.fn(() => stub);
    const fakeEnv = { HOME_CIRCUIT: { getByName } as unknown as Env["HOME_CIRCUIT"] };
    expect(HOME_CIRCUIT_NAME).toBe("ziper-home-v2");
    expect(HOME_CIRCUIT_LOCATION_HINT).toBe("apac-ne");
    expect(getHomeCircuit(fakeEnv)).toBe(stub);
    expect(getByName).toHaveBeenCalledWith("ziper-home-v2", { locationHint: "apac-ne" });
  });

  it("은퇴한_ziper-home-v1알람이실행되면_홈검사를중단하고_스토리지와알람을정리한다", async () => {
    const legacy = env.HOME_CIRCUIT.getByName("ziper-home-v1");
    await runInDurableObject(legacy, async (_instance, ctx) => {
      ctx.storage.sql.exec("CREATE TABLE IF NOT EXISTS circuit (id INTEGER PRIMARY KEY CHECK (id=1), state TEXT NOT NULL)");
      ctx.storage.sql.exec("INSERT OR REPLACE INTO circuit VALUES (1, ?)", JSON.stringify(initialState(Date.now())));
      await ctx.storage.setAlarm(Date.now() + 60_000);
    });
    expect(await legacy.decide()).toEqual({ target: "unavailable" });
    expect(await runDurableObjectAlarm(legacy)).toBe(true);
    expect(outbound).not.toHaveBeenCalled();
    await runInDurableObject(legacy, async (_instance, ctx) => {
      expect(await ctx.storage.getAlarm()).toBeNull();
      const tables = ctx.storage.sql.exec<{ name: string }>("SELECT name FROM sqlite_master WHERE type='table' AND name='circuit'").toArray();
      expect(tables).toEqual([]);
    });
  });

  it("CLOSED결정은_TTL내후속요청에서_DO호출없이캐시히트하고_만료후재조회한다", async () => {
    const baseNow = Date.now();
    await seed(initialState(baseNow));
    outbound.mockImplementation(() => Promise.resolve(new Response("ok")));
    const nowSpy = vi.spyOn(Date, "now").mockReturnValue(baseNow);

    const first = await exports.default.fetch("https://api.example.test/livez");
    expect(first.status).toBe(200);
    expect(first.headers.get("Server-Timing")).toMatch(/do;dur=\d+, origin;dur=\d+, do-cache;desc=miss/);

    // OPEN으로 바뀌어도 TTL 이내에는 캐시 히트로 DO를 재호출하지 않는다.
    await seed({ ...initialState(baseNow), mode: { kind: "OPEN", retryAt: baseNow + 120_000 } });
    nowSpy.mockReturnValue(baseNow + POLICY.homeDecisionCacheTtlMs - 1);
    const second = await exports.default.fetch("https://api.example.test/livez");
    expect(second.status).toBe(200);
    expect(second.headers.get("Server-Timing")).toMatch(/do;dur=0, origin;dur=\d+, do-cache;desc=hit/);
    expect(outbound).toHaveBeenCalledTimes(2);

    // /_ops/circuit은 캐시와 무관하게 항상 DO의 권위 상태를 반환한다.
    const ops = await exports.default.fetch("https://api.example.test/_ops/circuit", {
      headers: { Authorization: "Bearer ops-fixture-secret-token-32-bytes-long" }
    });
    expect(ops.status).toBe(200);
    expect(await ops.text()).toContain('"kind":"OPEN"');

    // TTL 만료 시점에는 DO를 다시 조회해 OPEN(503)을 반영한다.
    nowSpy.mockReturnValue(baseNow + POLICY.homeDecisionCacheTtlMs);
    const third = await exports.default.fetch("https://api.example.test/livez");
    expect(third.status).toBe(503);
    expect(outbound).toHaveBeenCalledTimes(2);
  });

  it("예약백업구간에진입하면_CLOSED캐시를우회하고_DO에즉시질의한다", async () => {
    // 02:59:59 KST (2026-12-05T17:59:59Z -> 2026-12-06T02:59:59+09:00)
    const beforeSchedule = Date.parse("2026-12-05T17:59:59.000Z");
    const stillBeforeSchedule = Date.parse("2026-12-05T17:59:59.500Z");
    const insideSchedule = Date.parse("2026-12-05T18:00:00.000Z");
    outbound.mockImplementation(() => Promise.resolve(new Response("ok")));
    const nowSpy = vi.spyOn(Date, "now").mockReturnValue(beforeSchedule);
    const decide = vi.fn()
      .mockResolvedValueOnce({ target: "home" })
      .mockResolvedValueOnce({ target: "unavailable" });
    const getByName = vi.fn(() => ({ decide }));
    const worker = (await import("../src/index")).default;
    const scheduledEnv = {
      ...env,
      SCHEDULE_ENABLED: "true",
      HOME_CIRCUIT: { getByName } as unknown as Env["HOME_CIRCUIT"]
    } as unknown as Env;

    const first = await worker.fetch(new Request("https://api.example.test/livez"), scheduledEnv);
    expect(first.status).toBe(200);
    expect(first.headers.get("Server-Timing")).toContain("do-cache;desc=miss");
    expect(decide).toHaveBeenCalledTimes(1);

    nowSpy.mockReturnValue(stillBeforeSchedule);
    const hit = await worker.fetch(new Request("https://api.example.test/livez"), scheduledEnv);
    expect(hit.status).toBe(200);
    expect(hit.headers.get("Server-Timing")).toContain("do-cache;desc=hit");
    expect(decide).toHaveBeenCalledTimes(1);

    // 03:00 KST 예약 백업 구간 진입 시 TTL이 남았어도 캐시를 우회해 DO에 즉시 질의한다.
    nowSpy.mockReturnValue(insideSchedule);
    const second = await worker.fetch(new Request("https://api.example.test/livez"), scheduledEnv);
    expect(second.status).toBe(503);
    expect(decide).toHaveBeenCalledTimes(2);
    expect(outbound).toHaveBeenCalledTimes(2);
  });

  it("프록시예외가발생하면_CLOSED캐시를무효화해_다음요청이DO를재조회한다", async () => {
    const baseNow = Date.now();
    await seed(initialState(baseNow));
    const nowSpy = vi.spyOn(Date, "now").mockReturnValue(baseNow);
    outbound.mockImplementationOnce(() => Promise.resolve(new Response("ok")));
    outbound.mockImplementationOnce(() => Promise.reject(new Error("transient home failure")));
    outbound.mockImplementationOnce(() => Promise.resolve(new Response("ok-after-recheck")));

    const first = await exports.default.fetch("https://api.example.test/livez");
    expect(first.status).toBe(200);
    expect(first.headers.get("Server-Timing")).toContain("do-cache;desc=miss");

    nowSpy.mockReturnValue(baseNow + 1_000);
    const failed = await exports.default.fetch("https://api.example.test/livez");
    expect(failed.status).toBe(503);

    nowSpy.mockReturnValue(baseNow + 1_500);
    const afterFailure = await exports.default.fetch("https://api.example.test/livez");
    expect(afterFailure.status).toBe(200);
    expect(afterFailure.headers.get("Server-Timing")).toContain("do-cache;desc=miss");
  });
});
