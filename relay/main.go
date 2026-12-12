package main

import (
	"context"
	"crypto/tls"
	"encoding/json"
	"errors"
	"io"
	"log"
	"net"
	"net/http"
	"net/http/httputil"
	"net/netip"
	"net/url"
	"os"
	"os/signal"
	"regexp"
	"strconv"
	"strings"
	"syscall"
	"time"
)

const (
	defaultPort                  = "8080"
	defaultUpstreamOrigin        = "https://api-ziper.joonamin.dev"
	defaultRegion                = "asia-northeast1"
	defaultProxySecretHeader     = "X-Ziper-Edge-Secret"
	minProxySecretBytes          = 32
	healthzPath                  = "/_relay/healthz"
	defaultResponseHeaderTimeout = 50 * time.Second
)

var (
	headerNamePattern = regexp.MustCompile(`^[A-Za-z0-9-]+$`)
	regionPattern     = regexp.MustCompile(`^[a-z0-9-]+$`)

	strippedInboundHeaders = []string{
		"CF-Access-Client-Id",
		"CF-Access-Client-Secret",
		"CF-Access-Jwt-Assertion",
		"X-Serverless-Authorization",
		"CF-Connecting-IP",
		"True-Client-IP",
		"X-Real-IP",
		"Forwarded",
		"X-Forwarded-For",
		"X-Forwarded-Host",
		"X-Forwarded-Proto",
	}
)

type Config struct {
	Port              string
	Upstream          *url.URL
	Region            string
	ClientIPHeader    string
	ProxySecretHeader string
	ProxySecret       string
}

func parseUpstreamOrigin(raw string) (*url.URL, error) {
	trimmed := strings.TrimSpace(raw)
	if trimmed == "" {
		return nil, errors.New("empty_upstream_origin")
	}
	u, err := url.Parse(trimmed)
	if err != nil {
		return nil, errors.New("invalid_upstream_origin")
	}
	if u.Scheme != "https" || u.Host == "" || u.User != nil {
		return nil, errors.New("upstream_must_be_https_origin")
	}
	if (u.Path != "" && u.Path != "/") || u.RawQuery != "" || u.Fragment != "" {
		return nil, errors.New("upstream_must_not_include_path_or_query")
	}
	host := strings.ToLower(u.Hostname())
	if host == "" || strings.HasSuffix(host, ".invalid") {
		return nil, errors.New("upstream_host_rejected")
	}
	u.Path = ""
	u.RawPath = ""
	return u, nil
}

func loadConfig(getenv func(string) string) (Config, error) {
	port := strings.TrimSpace(getenv("PORT"))
	if port == "" {
		port = defaultPort
	}
	portNum, err := strconv.Atoi(port)
	if err != nil || portNum < 1 || portNum > 65535 {
		return Config{}, errors.New("invalid_port")
	}

	upstreamRaw := strings.TrimSpace(getenv("UPSTREAM_ORIGIN"))
	if upstreamRaw == "" {
		upstreamRaw = defaultUpstreamOrigin
	}
	upstream, err := parseUpstreamOrigin(upstreamRaw)
	if err != nil {
		return Config{}, err
	}

	region := strings.TrimSpace(getenv("RELAY_REGION"))
	if region == "" {
		region = defaultRegion
	}
	if !regionPattern.MatchString(region) {
		return Config{}, errors.New("invalid_region")
	}

	clientIPHeader := strings.TrimSpace(getenv("RELAY_CLIENT_IP_HEADER"))
	proxySecretHeader := strings.TrimSpace(getenv("RELAY_PROXY_SECRET_HEADER"))
	if proxySecretHeader == "" {
		proxySecretHeader = defaultProxySecretHeader
	}
	proxySecret := strings.TrimSpace(getenv("RELAY_PROXY_SECRET"))

	if clientIPHeader != "" {
		if !headerNamePattern.MatchString(clientIPHeader) || !headerNamePattern.MatchString(proxySecretHeader) {
			return Config{}, errors.New("invalid_client_ip_header_name")
		}
		if strings.EqualFold(clientIPHeader, proxySecretHeader) {
			return Config{}, errors.New("conflicting_header_names")
		}
		for _, forbidden := range append([]string{"Host", "Authorization", "Cookie"}, strippedInboundHeaders...) {
			if strings.EqualFold(clientIPHeader, forbidden) || strings.EqualFold(proxySecretHeader, forbidden) {
				return Config{}, errors.New("reserved_header_name")
			}
		}
		if len([]byte(proxySecret)) < minProxySecretBytes {
			return Config{}, errors.New("proxy_secret_too_short")
		}
	}

	return Config{
		Port:              port,
		Upstream:          upstream,
		Region:            region,
		ClientIPHeader:    clientIPHeader,
		ProxySecretHeader: proxySecretHeader,
		ProxySecret:       proxySecret,
	}, nil
}

// extractClientIP selects the rightmost valid IP literal from X-Forwarded-For,
// which Google Front End appends from the actual client connection and clients cannot spoof.
func extractClientIP(r *http.Request) (string, bool) {
	xffValues := r.Header.Values("X-Forwarded-For")
	for i := len(xffValues) - 1; i >= 0; i-- {
		parts := strings.Split(xffValues[i], ",")
		for j := len(parts) - 1; j >= 0; j-- {
			if ip, ok := parsePublicLiteralIP(parts[j]); ok {
				return ip, true
			}
		}
	}
	host, _, err := net.SplitHostPort(strings.TrimSpace(r.RemoteAddr))
	if err != nil {
		host = strings.TrimSpace(r.RemoteAddr)
	}
	return parsePublicLiteralIP(host)
}

func parsePublicLiteralIP(raw string) (string, bool) {
	candidate := strings.TrimSpace(raw)
	if candidate == "" {
		return "", false
	}
	addr, err := netip.ParseAddr(candidate)
	if err != nil {
		return "", false
	}
	addr = addr.Unmap()
	if addr.IsUnspecified() || addr.IsMulticast() {
		return "", false
	}
	return addr.String(), true
}

// dialFastestResolvedIP resolves host via DNS and races TCP dials across all returned IPs
// (never hardcoding IPs), selecting the lowest-latency reachable edge and closing slower dials.
func dialFastestResolvedIP(dialer *net.Dialer, resolver *net.Resolver) func(context.Context, string, string) (net.Conn, error) {
	return func(ctx context.Context, network, addr string) (net.Conn, error) {
		host, port, err := net.SplitHostPort(addr)
		if err != nil {
			return dialer.DialContext(ctx, network, addr)
		}
		if _, parseErr := netip.ParseAddr(host); parseErr == nil {
			return dialer.DialContext(ctx, network, addr)
		}
		ips, err := resolver.LookupIPAddr(ctx, host)
		if err != nil || len(ips) <= 1 {
			return dialer.DialContext(ctx, network, addr)
		}

		raceCtx, cancel := context.WithCancel(ctx)
		defer cancel()

		type dialResult struct {
			conn net.Conn
			err  error
		}
		results := make(chan dialResult, len(ips))
		for _, ip := range ips {
			target := net.JoinHostPort(ip.IP.String(), port)
			go func(t string) {
				c, dErr := dialer.DialContext(raceCtx, network, t)
				results <- dialResult{conn: c, err: dErr}
			}(target)
		}

		var lastErr error
		var winner net.Conn
		for range ips {
			res := <-results
			if res.err == nil {
				if winner == nil {
					winner = res.conn
					cancel()
				} else {
					_ = res.conn.Close()
				}
			} else {
				lastErr = res.err
			}
		}
		if winner != nil {
			return winner, nil
		}
		return nil, lastErr
	}
}

func defaultTransport() *http.Transport {
	dialer := &net.Dialer{Timeout: 5 * time.Second, KeepAlive: 30 * time.Second}
	return &http.Transport{
		Proxy:                 http.ProxyFromEnvironment,
		DialContext:           dialFastestResolvedIP(dialer, net.DefaultResolver),
		ForceAttemptHTTP2:     true,
		MaxIdleConns:          100,
		MaxIdleConnsPerHost:   100,
		IdleConnTimeout:       90 * time.Second,
		TLSHandshakeTimeout:   5 * time.Second,
		ResponseHeaderTimeout: defaultResponseHeaderTimeout,
		ExpectContinueTimeout: 1 * time.Second,
		TLSClientConfig:       &tls.Config{MinVersion: tls.VersionTLS12},
	}
}

func logStaticEvent(logger *log.Logger, event string) {
	payload, _ := json.Marshal(map[string]string{"event": event})
	logger.Println(string(payload))
}

func newRelayHandler(cfg Config, transport http.RoundTripper, logger *log.Logger) http.Handler {
	if transport == nil {
		transport = defaultTransport()
	}
	if logger == nil {
		logger = log.New(os.Stdout, "", 0)
	}

	proxy := &httputil.ReverseProxy{
		Transport:     transport,
		FlushInterval: -1,
		ErrorLog:      log.New(io.Discard, "", 0),
		Rewrite: func(pr *httputil.ProxyRequest) {
			pr.SetURL(cfg.Upstream)
			if _, hasUA := pr.In.Header["User-Agent"]; !hasUA {
				pr.Out.Header.Set("User-Agent", "")
			}
			for _, h := range strippedInboundHeaders {
				pr.Out.Header.Del(h)
			}
			if cfg.ClientIPHeader != "" {
				pr.Out.Header.Del(cfg.ClientIPHeader)
				pr.Out.Header.Del(cfg.ProxySecretHeader)
				if ip, ok := extractClientIP(pr.In); ok {
					pr.Out.Header.Set(cfg.ClientIPHeader, ip)
					pr.Out.Header.Set(cfg.ProxySecretHeader, cfg.ProxySecret)
				}
			}
		},
		ModifyResponse: func(resp *http.Response) error {
			resp.Header.Set("X-Ziper-Relay", cfg.Region)
			return nil
		},
		ErrorHandler: func(w http.ResponseWriter, r *http.Request, _ error) {
			logStaticEvent(logger, "relay_upstream_unavailable")
			w.Header().Set("Content-Type", "application/json")
			w.Header().Set("Cache-Control", "no-store")
			w.Header().Set("X-Ziper-Relay", cfg.Region)
			w.WriteHeader(http.StatusBadGateway)
			_, _ = w.Write([]byte(`{"status":"unavailable"}`))
		},
	}

	healthPayload, _ := json.Marshal(map[string]string{
		"status": "ok",
		"region": cfg.Region,
	})

	return http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.URL.Path == healthzPath {
			if r.Method != http.MethodGet && r.Method != http.MethodHead {
				w.Header().Set("Cache-Control", "no-store")
				w.WriteHeader(http.StatusMethodNotAllowed)
				return
			}
			w.Header().Set("Content-Type", "application/json")
			w.Header().Set("Cache-Control", "no-store")
			w.Header().Set("X-Ziper-Relay", cfg.Region)
			w.WriteHeader(http.StatusOK)
			if r.Method == http.MethodGet {
				_, _ = w.Write(healthPayload)
			}
			return
		}
		proxy.ServeHTTP(w, r)
	})
}

func main() {
	logger := log.New(os.Stdout, "", 0)
	cfg, err := loadConfig(os.Getenv)
	if err != nil {
		logStaticEvent(logger, "relay_invalid_configuration")
		os.Exit(1)
	}

	srv := &http.Server{
		Addr:              ":" + cfg.Port,
		Handler:           newRelayHandler(cfg, defaultTransport(), logger),
		ReadHeaderTimeout: 10 * time.Second,
	}

	ctx, stop := signal.NotifyContext(context.Background(), syscall.SIGTERM, syscall.SIGINT)
	defer stop()

	go func() {
		<-ctx.Done()
		shutdownCtx, cancel := context.WithTimeout(context.Background(), 10*time.Second)
		defer cancel()
		_ = srv.Shutdown(shutdownCtx)
		logStaticEvent(logger, "relay_shutdown")
	}()

	logStaticEvent(logger, "relay_started")
	if err := srv.ListenAndServe(); err != nil && !errors.Is(err, http.ErrServerClosed) {
		logStaticEvent(logger, "relay_listen_failed")
		os.Exit(1)
	}
}
