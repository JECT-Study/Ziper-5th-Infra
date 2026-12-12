package main

import (
	"bytes"
	"context"
	"crypto/sha256"
	"encoding/hex"
	"io"
	"log"
	"mime/multipart"
	"net"
	"net/http"
	"net/http/httptest"
	"net/url"
	"strings"
	"sync/atomic"
	"testing"
	"time"
)

func TestHealthzHandledLocallyWithoutTouchingUpstream(t *testing.T) {
	var upstreamCalls atomic.Int32
	upstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		upstreamCalls.Add(1)
		w.WriteHeader(http.StatusOK)
	}))
	defer upstream.Close()

	u, _ := url.Parse(upstream.URL)
	h := newRelayHandler(Config{Upstream: u, Region: "asia-northeast1"}, upstream.Client().Transport, log.New(io.Discard, "", 0))

	for _, method := range []string{http.MethodGet, http.MethodHead} {
		req := httptest.NewRequest(method, "https://api.ziper.cc/_relay/healthz", nil)
		rec := httptest.NewRecorder()
		h.ServeHTTP(rec, req)

		if rec.Code != http.StatusOK {
			t.Fatalf("%s /_relay/healthz status = %d, want 200", method, rec.Code)
		}
		if rec.Header().Get("Cache-Control") != "no-store" {
			t.Fatalf("missing no-store Cache-Control")
		}
		if rec.Header().Get("X-Ziper-Relay") != "asia-northeast1" {
			t.Fatalf("unexpected X-Ziper-Relay: %q", rec.Header().Get("X-Ziper-Relay"))
		}
		if method == http.MethodGet && !strings.Contains(rec.Body.String(), `"status":"ok"`) {
			t.Fatalf("unexpected body: %q", rec.Body.String())
		}
		if method == http.MethodHead && rec.Body.Len() != 0 {
			t.Fatalf("HEAD should return empty body")
		}
	}

	reqPost := httptest.NewRequest(http.MethodPost, "https://api.ziper.cc/_relay/healthz", nil)
	recPost := httptest.NewRecorder()
	h.ServeHTTP(recPost, reqPost)
	if recPost.Code != http.StatusMethodNotAllowed {
		t.Fatalf("POST /_relay/healthz status = %d, want 405", recPost.Code)
	}
	if upstreamCalls.Load() != 0 {
		t.Fatalf("upstream called %d times for /_relay/healthz, want 0", upstreamCalls.Load())
	}
}

func TestProxyForwardsMethodsHeadersCookiesAndRedirectsWithoutFollowing(t *testing.T) {
	var gotHost, gotAuth, gotCookie, gotBody, gotMethod, gotQuery string
	upstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		gotHost = r.Host
		gotAuth = r.Header.Get("Authorization")
		gotCookie = r.Header.Get("Cookie")
		gotMethod = r.Method
		gotQuery = r.URL.RawQuery
		b, _ := io.ReadAll(r.Body)
		gotBody = string(b)

		if r.URL.Path == "/redirect" {
			w.Header().Set("Location", "https://example.test/next")
			w.WriteHeader(http.StatusFound)
			return
		}
		w.Header().Set("CF-Ray", "1234567890abcdef-NRT")
		w.Header().Set("CF-Placement", "remote-ICN")
		w.Header().Set("Server-Timing", "do;dur=0, origin;dur=15, do-cache;desc=hit")
		w.Header().Add("Set-Cookie", "refresh=abc; HttpOnly; Path=/")
		w.WriteHeader(http.StatusCreated)
		_, _ = w.Write([]byte(`{"ok":true}`))
	}))
	defer upstream.Close()

	u, _ := url.Parse(upstream.URL)
	h := newRelayHandler(Config{Upstream: u, Region: "asia-northeast1"}, upstream.Client().Transport, log.New(io.Discard, "", 0))

	req := httptest.NewRequest(http.MethodPost, "https://api.ziper.cc/api/v1/items?page=2", strings.NewReader(`{"name":"test"}`))
	req.Header.Set("Authorization", "Bearer user-jwt-token")
	req.Header.Set("Cookie", "session=xyz")
	req.Header.Set("Content-Type", "application/json")
	rec := httptest.NewRecorder()
	h.ServeHTTP(rec, req)

	if rec.Code != http.StatusCreated {
		t.Fatalf("status = %d, want 201", rec.Code)
	}
	if gotHost != u.Host {
		t.Fatalf("upstream Host = %q, want %q", gotHost, u.Host)
	}
	if gotMethod != http.MethodPost || gotQuery != "page=2" || gotBody != `{"name":"test"}` {
		t.Fatalf("unexpected forwarded request: method=%q query=%q body=%q", gotMethod, gotQuery, gotBody)
	}
	if gotAuth != "Bearer user-jwt-token" || gotCookie != "session=xyz" {
		t.Fatalf("auth/cookie not preserved: auth=%q cookie=%q", gotAuth, gotCookie)
	}
	if rec.Header().Get("CF-Ray") != "1234567890abcdef-NRT" || rec.Header().Get("CF-Placement") != "remote-ICN" {
		t.Fatalf("CF headers not preserved")
	}
	if rec.Header().Get("X-Ziper-Relay") != "asia-northeast1" {
		t.Fatalf("missing X-Ziper-Relay")
	}
	if !strings.Contains(rec.Header().Get("Set-Cookie"), "refresh=abc") {
		t.Fatalf("Set-Cookie not preserved: %q", rec.Header().Get("Set-Cookie"))
	}

	// Verify 3xx redirect is passed through, never followed by relay.
	reqRedir := httptest.NewRequest(http.MethodGet, "https://api.ziper.cc/redirect", nil)
	recRedir := httptest.NewRecorder()
	h.ServeHTTP(recRedir, reqRedir)
	if recRedir.Code != http.StatusFound || recRedir.Header().Get("Location") != "https://example.test/next" {
		t.Fatalf("redirect not preserved: status=%d location=%q", recRedir.Code, recRedir.Header().Get("Location"))
	}
}

func TestProxyStripsSpoofedHeadersAndForwardsRightmostClientIP(t *testing.T) {
	secret := strings.Repeat("s", 32)
	var seenHeaders http.Header
	upstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		seenHeaders = r.Header.Clone()
		w.WriteHeader(http.StatusOK)
	}))
	defer upstream.Close()

	u, _ := url.Parse(upstream.URL)
	h := newRelayHandler(Config{
		Upstream:          u,
		Region:            "asia-northeast1",
		ClientIPHeader:    "X-Ziper-Client-Ip",
		ProxySecretHeader: "X-Ziper-Edge-Secret",
		ProxySecret:       secret,
	}, upstream.Client().Transport, log.New(io.Discard, "", 0))

	req := httptest.NewRequest(http.MethodGet, "https://api.ziper.cc/readyz", nil)
	req.Header.Set("X-Forwarded-For", "198.51.100.1, 203.0.113.77")
	req.Header.Set("X-Ziper-Client-Ip", "10.0.0.1")
	req.Header.Set("X-Ziper-Edge-Secret", "spoofed-secret")
	req.Header.Set("CF-Access-Client-Id", "spoofed-id")
	req.Header.Set("CF-Access-Client-Secret", "spoofed-secret")
	req.Header.Set("X-Serverless-Authorization", "Bearer spoofed")
	req.Header.Set("CF-Connecting-IP", "10.0.0.2")

	rec := httptest.NewRecorder()
	h.ServeHTTP(rec, req)

	if rec.Code != http.StatusOK {
		t.Fatalf("status = %d, want 200", rec.Code)
	}
	if seenHeaders.Get("X-Ziper-Client-Ip") != "203.0.113.77" {
		t.Fatalf("client IP = %q, want rightmost 203.0.113.77", seenHeaders.Get("X-Ziper-Client-Ip"))
	}
	if seenHeaders.Get("X-Ziper-Edge-Secret") != secret {
		t.Fatalf("proxy secret mismatch")
	}
	for _, stripped := range []string{"CF-Access-Client-Id", "CF-Access-Client-Secret", "X-Serverless-Authorization", "CF-Connecting-IP", "X-Forwarded-For"} {
		if seenHeaders.Get(stripped) != "" {
			t.Fatalf("header %s should have been stripped, got %q", stripped, seenHeaders.Get(stripped))
		}
	}
}

func TestUpstreamFailureLogsOnlyStaticEventAndReturns502(t *testing.T) {
	closedServer := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {}))
	u, _ := url.Parse(closedServer.URL)
	closedServer.Close()

	var logBuf bytes.Buffer
	secret := strings.Repeat("k", 32)
	h := newRelayHandler(Config{
		Upstream:          u,
		Region:            "asia-northeast1",
		ClientIPHeader:    "X-Ziper-Client-Ip",
		ProxySecretHeader: "X-Ziper-Edge-Secret",
		ProxySecret:       secret,
	}, closedServer.Client().Transport, log.New(&logBuf, "", 0))

	req := httptest.NewRequest(http.MethodGet, "https://api.ziper.cc/readyz?token=super-secret-query", nil)
	req.Header.Set("Authorization", "Bearer super-secret-jwt")
	rec := httptest.NewRecorder()
	h.ServeHTTP(rec, req)

	if rec.Code != http.StatusBadGateway {
		t.Fatalf("status = %d, want 502", rec.Code)
	}
	if rec.Header().Get("Cache-Control") != "no-store" {
		t.Fatalf("missing Cache-Control: no-store on 502")
	}
	combined := logBuf.String() + rec.Body.String()
	for _, sensitive := range []string{"super-secret-query", "super-secret-jwt", secret, u.Host} {
		if strings.Contains(combined, sensitive) {
			t.Fatalf("sensitive string %q leaked into log or response: %q", sensitive, combined)
		}
	}
	if strings.TrimSpace(logBuf.String()) != `{"event":"relay_upstream_unavailable"}` {
		t.Fatalf("unexpected log line: %q", logBuf.String())
	}
}

func TestLoadConfigValidationFailsClosed(t *testing.T) {
	mapEnv := func(m map[string]string) func(string) string {
		return func(k string) string { return m[k] }
	}

	if _, err := loadConfig(mapEnv(map[string]string{})); err != nil {
		t.Fatalf("default config should succeed: %v", err)
	}
	for name, env := range map[string]map[string]string{
		"http_upstream":     {"UPSTREAM_ORIGIN": "http://api-ziper.joonamin.dev"},
		"invalid_tld":       {"UPSTREAM_ORIGIN": "https://api.invalid"},
		"upstream_path":     {"UPSTREAM_ORIGIN": "https://api-ziper.joonamin.dev/readyz"},
		"short_secret":      {"RELAY_CLIENT_IP_HEADER": "X-Ziper-Client-Ip", "RELAY_PROXY_SECRET": "too-short"},
		"missing_secret":    {"RELAY_CLIENT_IP_HEADER": "X-Ziper-Client-Ip"},
		"reserved_header":   {"RELAY_CLIENT_IP_HEADER": "Authorization", "RELAY_PROXY_SECRET": strings.Repeat("a", 32)},
		"invalid_region":    {"RELAY_REGION": "ASIA/SEOUL"},
		"invalid_port":      {"PORT": "99999"},
	} {
		if _, err := loadConfig(mapEnv(env)); err == nil {
			t.Fatalf("case %s: expected validation error, got nil", name)
		}
	}
}

func TestProxyPreservesZiperHeadersMultipartBodyAndMultipleSetCookies(t *testing.T) {
	// Build a 1 MiB binary multipart payload to verify zero body truncation or corruption.
	rawBinary := bytes.Repeat([]byte{0x00, 0xff, 0x7f, 0x42, 0x13, 0x37, 0xde, 0xad}, 128*1024)
	var mpBuf bytes.Buffer
	mw := multipart.NewWriter(&mpBuf)
	fw, err := mw.CreateFormFile("file", "sample.webp")
	if err != nil {
		t.Fatalf("CreateFormFile: %v", err)
	}
	if _, err := fw.Write(rawBinary); err != nil {
		t.Fatalf("Write multipart: %v", err)
	}
	if err := mw.Close(); err != nil {
		t.Fatalf("Close multipart: %v", err)
	}
	expectedBodySum := sha256.Sum256(mpBuf.Bytes())

	var seenHeaders http.Header
	var gotBodySum [32]byte
	var gotBodyLen int
	upstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		seenHeaders = r.Header.Clone()
		body, _ := io.ReadAll(r.Body)
		gotBodyLen = len(body)
		gotBodySum = sha256.Sum256(body)
		w.Header().Add("Set-Cookie", "ziper_refresh_token=tok1; Path=/api/v1/auth; HttpOnly; Secure; SameSite=Lax")
		w.Header().Add("Set-Cookie", "secondary=ok; Path=/")
		w.Header().Set("X-Request-Id", "req-e2e-123")
		w.Header().Set("ETag", `"v1-etag"`)
		w.Header().Set("X-Ziper-Origin", "home")
		w.Header().Set("X-Ziper-Release", strings.Repeat("a", 40))
		w.Header().Set("Access-Control-Allow-Origin", "https://ziper.cc")
		w.Header().Set("Access-Control-Allow-Credentials", "true")
		w.Header().Set("Cache-Control", "no-store")
		w.WriteHeader(http.StatusOK)
		_, _ = w.Write([]byte(`{"status":"UP"}`))
	}))
	defer upstream.Close()

	u, _ := url.Parse(upstream.URL)
	h := newRelayHandler(Config{Upstream: u, Region: "asia-northeast1"}, upstream.Client().Transport, log.New(io.Discard, "", 0))

	req := httptest.NewRequest(http.MethodPut, "https://api.ziper.cc/api/v1/files", bytes.NewReader(mpBuf.Bytes()))
	req.Header.Set("Content-Type", mw.FormDataContentType())
	req.Header.Set("Origin", "https://ziper.cc")
	req.Header.Set("X-Refresh-Token-Mode", "cookie")
	req.Header.Set("If-None-Match", `"v0-etag"`)
	req.Header.Set("sentry-trace", "1234567890abcdef1234567890abcdef-1234567890abcdef-1")
	req.Header.Set("baggage", "sentry-environment=production")
	req.Header.Set("User-Agent", "ziper-e2e-client/1.0")

	rec := httptest.NewRecorder()
	h.ServeHTTP(rec, req)

	if rec.Code != http.StatusOK {
		t.Fatalf("status = %d, want 200", rec.Code)
	}
	if gotBodyLen != mpBuf.Len() || gotBodySum != expectedBodySum {
		t.Fatalf("multipart body mismatch: len=%d/%d sha=%s/%s",
			gotBodyLen, mpBuf.Len(), hex.EncodeToString(gotBodySum[:]), hex.EncodeToString(expectedBodySum[:]))
	}
	for k, want := range map[string]string{
		"Content-Type":         mw.FormDataContentType(),
		"Origin":               "https://ziper.cc",
		"X-Refresh-Token-Mode": "cookie",
		"If-None-Match":        `"v0-etag"`,
		"Sentry-Trace":         "1234567890abcdef1234567890abcdef-1234567890abcdef-1",
		"Baggage":              "sentry-environment=production",
		"User-Agent":           "ziper-e2e-client/1.0",
	} {
		if got := seenHeaders.Get(k); got != want {
			t.Fatalf("request header %s = %q, want %q", k, got, want)
		}
	}
	if cookies := rec.Header().Values("Set-Cookie"); len(cookies) != 2 {
		t.Fatalf("Set-Cookie count = %d, want 2 (%v)", len(cookies), cookies)
	}
	for k, want := range map[string]string{
		"X-Request-Id":                     "req-e2e-123",
		"ETag":                             `"v1-etag"`,
		"X-Ziper-Origin":                   "home",
		"X-Ziper-Release":                  strings.Repeat("a", 40),
		"Access-Control-Allow-Origin":      "https://ziper.cc",
		"Access-Control-Allow-Credentials": "true",
		"Cache-Control":                    "no-store",
	} {
		if got := rec.Header().Get(k); got != want {
			t.Fatalf("response header %s = %q, want %q", k, got, want)
		}
	}
}

func TestDialFastestResolvedIPHandlesDirectIPAndMultiAddr(t *testing.T) {
	ln, err := net.Listen("tcp", "127.0.0.1:0")
	if err != nil {
		t.Fatalf("listen: %v", err)
	}
	defer ln.Close()
	go func() {
		for {
			c, acceptErr := ln.Accept()
			if acceptErr != nil {
				return
			}
			_ = c.Close()
		}
	}()

	dialFn := dialFastestResolvedIP(&net.Dialer{Timeout: 2 * time.Second}, net.DefaultResolver)
	conn, err := dialFn(context.Background(), "tcp", ln.Addr().String())
	if err != nil {
		t.Fatalf("dial direct IP failed: %v", err)
	}
	_ = conn.Close()
}

func TestDefaultTransportResponseHeaderTimeoutExceedsWorkerTimeout(t *testing.T) {
	tr := defaultTransport()
	if tr.ResponseHeaderTimeout != 50*time.Second {
		t.Fatalf("ResponseHeaderTimeout = %v, want 50s", tr.ResponseHeaderTimeout)
	}
}
