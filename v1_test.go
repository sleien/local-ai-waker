package main

import (
	"bytes"
	"context"
	"encoding/json"
	"io"
	"mime/multipart"
	"net"
	"net/http"
	"net/http/httptest"
	"net/url"
	"strconv"
	"strings"
	"sync"
	"sync/atomic"
	"testing"
	"time"
)

const (
	testWakerKey    = "waker-key"
	testUpstreamKey = "litellm-master-key"
)

// echo is what the fake upstreams send back: who answered and what arrived.
type echo struct {
	Upstream    string `json:"upstream"`
	Method      string `json:"method"`
	Path        string `json:"path"`
	Auth        string `json:"auth"`
	APIKey      string `json:"api_key"`
	ContentType string `json:"content_type"`
	Body        string `json:"body"`
}

func echoHandler(name string) http.Handler {
	return http.HandlerFunc(func(rw http.ResponseWriter, r *http.Request) {
		body, _ := io.ReadAll(r.Body)
		writeJSON(rw, http.StatusOK, echo{
			Upstream:    name,
			Method:      r.Method,
			Path:        r.URL.Path,
			Auth:        r.Header.Get("Authorization"),
			APIKey:      r.Header.Get("X-Api-Key"),
			ContentType: r.Header.Get("Content-Type"),
			Body:        string(body),
		})
	})
}

func serverPort(t *testing.T, srv *httptest.Server) int {
	t.Helper()
	u, err := url.Parse(srv.URL)
	if err != nil {
		t.Fatal(err)
	}
	port, err := strconv.Atoi(u.Port())
	if err != nil {
		t.Fatal(err)
	}
	return port
}

// freePort returns a port nothing listens on, so the probe sees a sleeping box.
func freePort(t *testing.T) int {
	t.Helper()
	ln, err := net.Listen("tcp", "127.0.0.1:0")
	if err != nil {
		t.Fatal(err)
	}
	port := ln.Addr().(*net.TCPAddr).Port
	_ = ln.Close()
	return port
}

// serveOn starts h on a fixed port, the way a service comes up after resume.
func serveOn(t *testing.T, port int, h http.Handler) {
	t.Helper()
	ln, err := net.Listen("tcp", net.JoinHostPort("127.0.0.1", strconv.Itoa(port)))
	if err != nil {
		t.Errorf("listen on %d: %v", port, err)
		return
	}
	srv := &http.Server{Handler: h}
	go func() { _ = srv.Serve(ln) }()
	t.Cleanup(func() { _ = srv.Close() })
}

// wolSink receives the magic packets and calls onWake on the first one.
func wolSink(t *testing.T, onWake func()) (target string, packets *atomic.Int32) {
	t.Helper()
	pc, err := net.ListenPacket("udp4", "127.0.0.1:0")
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { _ = pc.Close() })

	packets = &atomic.Int32{}
	var once sync.Once
	go func() {
		buf := make([]byte, 512)
		for {
			n, _, err := pc.ReadFrom(buf)
			if err != nil {
				return
			}
			if n != 102 || !bytes.Equal(buf[:6], []byte{0xff, 0xff, 0xff, 0xff, 0xff, 0xff}) {
				t.Errorf("not a magic packet: %d bytes", n)
				continue
			}
			packets.Add(1)
			if onWake != nil {
				once.Do(onWake)
			}
		}
	}()
	return pc.LocalAddr().String(), packets
}

func testConfig(ollamaPort, v1Port int, wolTarget string) Config {
	cfg := Config{
		TargetHost:    "127.0.0.1",
		TargetPort:    ollamaPort,
		V1TargetPort:  v1Port,
		MAC:           net.HardwareAddr{0x00, 0x11, 0x22, 0x33, 0x44, 0x55},
		WOLTargets:    []string{wolTarget},
		WakeTimeout:   5 * time.Second,
		ProbeInterval: 20 * time.Millisecond,
		ProbeTimeout:  200 * time.Millisecond,
		WOLRepeat:     time.Second,
		APIKeys:       []string{testWakerKey},
	}
	if v1Port > 0 {
		cfg.V1UpstreamKey = testUpstreamKey
	}
	return cfg
}

// newTestProxy serves the public listener of a waker, auth guard included.
func newTestProxy(t *testing.T, cfg Config) (*Waker, *httptest.Server) {
	t.Helper()
	w := newWaker(cfg, newCatalog(""))
	srv := httptest.NewServer(w.apiKeyGuard(w.proxyHandler()))
	t.Cleanup(srv.Close)
	return w, srv
}

func doJSON(t *testing.T, method, u, body string, header map[string]string) (*http.Response, echo) {
	t.Helper()
	req, err := http.NewRequest(method, u, strings.NewReader(body))
	if err != nil {
		t.Fatal(err)
	}
	req.Header.Set("Content-Type", "application/json")
	for k, v := range header {
		req.Header.Set(k, v)
	}
	resp, err := http.DefaultClient.Do(req)
	if err != nil {
		t.Fatal(err)
	}
	defer resp.Body.Close()
	raw, _ := io.ReadAll(resp.Body)
	var e echo
	_ = json.Unmarshal(raw, &e)
	if e.Upstream == "" {
		e.Body = string(raw) // not an echo: keep the error body for the failure message
	}
	return resp, e
}

func TestV1SplitRoutesAndInjectsUpstreamKey(t *testing.T) {
	ollama := httptest.NewServer(echoHandler("ollama"))
	defer ollama.Close()
	litellm := httptest.NewServer(echoHandler("litellm"))
	defer litellm.Close()

	wol, packets := wolSink(t, nil)
	_, proxy := newTestProxy(t, testConfig(serverPort(t, ollama), serverPort(t, litellm), wol))

	clientAuth := map[string]string{"Authorization": "Bearer " + testWakerKey, "X-Api-Key": testWakerKey}

	cases := []struct {
		method, path, upstream, auth string
	}{
		{http.MethodPost, "/v1/chat/completions", "litellm", "Bearer " + testUpstreamKey},
		{http.MethodPost, "/v1/images/generations", "litellm", "Bearer " + testUpstreamKey},
		{http.MethodPost, "/v1/embeddings", "litellm", "Bearer " + testUpstreamKey},
		{http.MethodPost, "/api/chat", "ollama", ""},
		{http.MethodPost, "/api/generate", "ollama", ""},
		{http.MethodGet, "/api/ps", "ollama", ""},
	}
	for _, tc := range cases {
		t.Run(tc.method+" "+tc.path, func(t *testing.T) {
			resp, got := doJSON(t, tc.method, proxy.URL+tc.path, `{"model":"x"}`, clientAuth)
			if resp.StatusCode != http.StatusOK {
				t.Fatalf("status %d: %s", resp.StatusCode, got.Body)
			}
			if got.Upstream != tc.upstream || got.Path != tc.path {
				t.Fatalf("went to %s %s, want %s %s", got.Upstream, got.Path, tc.upstream, tc.path)
			}
			if got.Auth != tc.auth {
				t.Fatalf("upstream saw Authorization %q, want %q", got.Auth, tc.auth)
			}
			if got.APIKey != "" {
				t.Fatalf("client X-Api-Key leaked upstream: %q", got.APIKey)
			}
			if resp.Header.Get("X-Waker-Cold-Start") != "" {
				t.Fatal("online workstation reported as cold start")
			}
		})
	}

	// The waker's own key still guards the split route.
	resp, _ := doJSON(t, http.MethodPost, proxy.URL+"/v1/chat/completions", `{}`, map[string]string{"Authorization": "Bearer " + testUpstreamKey})
	if resp.StatusCode != http.StatusUnauthorized {
		t.Fatalf("LiteLLM key accepted by the waker: status %d", resp.StatusCode)
	}
	if n := packets.Load(); n != 0 {
		t.Fatalf("sent %d magic packets to an awake workstation", n)
	}
}

func TestWithoutV1PortEverythingGoesToOllama(t *testing.T) {
	ollama := httptest.NewServer(echoHandler("ollama"))
	defer ollama.Close()

	wol, _ := wolSink(t, nil)
	cfg := testConfig(serverPort(t, ollama), 0, wol)
	if cfg.V1Split() || cfg.V1UpstreamKey != "" {
		t.Fatal("test config should not split /v1")
	}
	_, proxy := newTestProxy(t, cfg)

	for _, path := range []string{"/v1/chat/completions", "/v1/images/generations", "/api/chat"} {
		resp, got := doJSON(t, http.MethodPost, proxy.URL+path, `{}`, map[string]string{"Authorization": "Bearer " + testWakerKey})
		if resp.StatusCode != http.StatusOK || got.Upstream != "ollama" {
			t.Fatalf("%s: status %d, upstream %q", path, resp.StatusCode, got.Upstream)
		}
		if got.Auth != "" {
			t.Fatalf("%s: waker key forwarded to Ollama: %q", path, got.Auth)
		}
	}
}

// Image requests use a model just like chat does, so they must wake the PC.
// LiteLLM comes up after Ollama here, as after a full boot: the waker has to
// wait for it instead of answering 502.
func TestImageRequestsWakeWorkstation(t *testing.T) {
	multipartBody := func() (string, string) {
		var buf bytes.Buffer
		mw := multipart.NewWriter(&buf)
		_ = mw.WriteField("model", "qwen-image-edit")
		_ = mw.WriteField("prompt", "add a hat")
		fw, _ := mw.CreateFormFile("image", "in.png")
		_, _ = fw.Write([]byte("PNG fake bytes")) // ASCII: the JSON echo would mangle binary
		_ = mw.Close()
		return buf.String(), mw.FormDataContentType()
	}

	cases := []struct {
		name, path string
		body       func() (string, string)
	}{
		{"generations", "/v1/images/generations", func() (string, string) {
			return `{"model":"z-image-turbo","prompt":"a cat","size":"1024x1024"}`, "application/json"
		}},
		{"edits", "/v1/images/edits", multipartBody},
		{"chat", "/v1/chat/completions", func() (string, string) {
			return `{"model":"qwen3-vl:8b","messages":[]}`, "application/json"
		}},
	}

	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			ollamaPort, litellmPort := freePort(t), freePort(t)
			wol, packets := wolSink(t, func() {
				serveOn(t, ollamaPort, echoHandler("ollama"))
				time.AfterFunc(300*time.Millisecond, func() { serveOn(t, litellmPort, echoHandler("litellm")) })
			})
			_, proxy := newTestProxy(t, testConfig(ollamaPort, litellmPort, wol))

			body, contentType := tc.body()
			req, _ := http.NewRequest(http.MethodPost, proxy.URL+tc.path, strings.NewReader(body))
			req.Header.Set("Content-Type", contentType)
			req.Header.Set("Authorization", "Bearer "+testWakerKey)
			resp, err := http.DefaultClient.Do(req)
			if err != nil {
				t.Fatal(err)
			}
			defer resp.Body.Close()
			raw, _ := io.ReadAll(resp.Body)

			if resp.StatusCode != http.StatusOK {
				t.Fatalf("status %d: %s", resp.StatusCode, raw)
			}
			if packets.Load() == 0 {
				t.Fatal("no magic packet sent")
			}
			if resp.Header.Get("X-Waker-Cold-Start") != "1" {
				t.Fatal("missing X-Waker-Cold-Start on a woken request")
			}
			var got echo
			if err := json.Unmarshal(raw, &got); err != nil {
				t.Fatalf("decode %s: %v", raw, err)
			}
			if got.Upstream != "litellm" || got.Path != tc.path {
				t.Fatalf("went to %s %s", got.Upstream, got.Path)
			}
			if got.Auth != "Bearer "+testUpstreamKey {
				t.Fatalf("upstream key not injected: %q", got.Auth)
			}
			if got.ContentType != contentType || got.Body != body {
				t.Fatalf("body changed on the way: %q %q", got.ContentType, got.Body)
			}
		})
	}
}

func TestV1ModelsCachedFromLiteLLM(t *testing.T) {
	const models = `{"object":"list","data":[{"id":"z-image-turbo","object":"model"},{"id":"qwen3-vl:8b","object":"model"}]}`

	ollama := httptest.NewServer(http.HandlerFunc(func(rw http.ResponseWriter, r *http.Request) {
		if r.Header.Get("Authorization") != "" {
			t.Errorf("Ollama got credentials on %s", r.URL.Path)
		}
		switch r.URL.Path {
		case "/api/tags":
			writeJSON(rw, http.StatusOK, map[string]any{"models": []map[string]string{{"name": "qwen3-vl:8b"}}})
		case "/api/version":
			writeJSON(rw, http.StatusOK, map[string]string{"version": "0.12.0"})
		default:
			http.NotFound(rw, r)
		}
	}))
	litellmHits := &atomic.Int32{}
	litellm := httptest.NewServer(http.HandlerFunc(func(rw http.ResponseWriter, r *http.Request) {
		litellmHits.Add(1)
		if r.Header.Get("Authorization") != "Bearer "+testUpstreamKey {
			writeJSON(rw, http.StatusUnauthorized, map[string]any{"error": map[string]string{"message": "bad key"}})
			return
		}
		if r.URL.Path != "/v1/models" {
			http.NotFound(rw, r)
			return
		}
		rw.Header().Set("Content-Type", "application/json")
		_, _ = io.WriteString(rw, models)
	}))

	wol, packets := wolSink(t, nil)
	cfg := testConfig(serverPort(t, ollama), serverPort(t, litellm), wol)
	w, proxy := newTestProxy(t, cfg)

	w.refreshCatalog(context.Background())
	if e, ok := w.catalog.Get("/v1/models"); !ok || string(e.Body) != models {
		t.Fatalf("/v1/models not cached from LiteLLM: %v %s", ok, e.Body)
	}
	if _, ok := w.catalog.Get("/api/tags"); !ok {
		t.Fatal("/api/tags not cached from Ollama")
	}
	if litellmHits.Load() != 1 {
		t.Fatalf("LiteLLM hit %d times by the refresh, want only /v1/models", litellmHits.Load())
	}

	// A wrong key leaves /v1/models uncached but must not block the Ollama paths.
	bad := cfg
	bad.V1UpstreamKey = "wrong"
	wb := newWaker(bad, newCatalog(""))
	wb.refreshCatalog(context.Background())
	if _, ok := wb.catalog.Get("/v1/models"); ok {
		t.Fatal("cached a 401 from LiteLLM")
	}
	if _, ok := wb.catalog.Get("/api/version"); !ok {
		t.Fatal("LiteLLM failure stopped the Ollama refresh")
	}

	// Workstation asleep: the list comes from the cache and nothing wakes.
	ollama.Close()
	litellm.Close()

	auth := map[string]string{"Authorization": "Bearer " + testWakerKey}
	get := func(path string) (*http.Response, string) {
		req, _ := http.NewRequest(http.MethodGet, proxy.URL+path, nil)
		for k, v := range auth {
			req.Header.Set(k, v)
		}
		resp, err := http.DefaultClient.Do(req)
		if err != nil {
			t.Fatal(err)
		}
		defer resp.Body.Close()
		raw, _ := io.ReadAll(resp.Body)
		return resp, string(raw)
	}

	resp, body := get("/v1/models")
	if resp.StatusCode != http.StatusOK || resp.Header.Get("X-Waker-Cached") != "1" || body != models {
		t.Fatalf("/v1/models while asleep: %d cached=%q %s", resp.StatusCode, resp.Header.Get("X-Waker-Cached"), body)
	}
	resp, body = get("/v1/models/z-image-turbo")
	if resp.StatusCode != http.StatusOK || !strings.Contains(body, `"z-image-turbo"`) {
		t.Fatalf("/v1/models/z-image-turbo while asleep: %d %s", resp.StatusCode, body)
	}
	resp, body = get("/v1/models/nope")
	if resp.StatusCode != http.StatusNotFound || !strings.Contains(body, "model 'nope' not found") {
		t.Fatalf("/v1/models/nope while asleep: %d %s", resp.StatusCode, body)
	}
	if n := packets.Load(); n != 0 {
		t.Fatalf("model list woke the workstation (%d packets)", n)
	}
}

// A live /v1/models answer from LiteLLM lands in the cache on its way through.
func TestV1ModelsCapturedThroughProxy(t *testing.T) {
	ollama := httptest.NewServer(echoHandler("ollama"))
	defer ollama.Close()
	litellm := httptest.NewServer(http.HandlerFunc(func(rw http.ResponseWriter, r *http.Request) {
		writeJSON(rw, http.StatusOK, map[string]any{"object": "list", "data": []map[string]string{{"id": "qwen-image-edit"}}})
	}))
	defer litellm.Close()

	wol, _ := wolSink(t, nil)
	w, proxy := newTestProxy(t, testConfig(serverPort(t, ollama), serverPort(t, litellm), wol))

	resp, _ := doJSON(t, http.MethodGet, proxy.URL+"/v1/models", "", map[string]string{"Authorization": "Bearer " + testWakerKey})
	if resp.StatusCode != http.StatusOK {
		t.Fatalf("status %d", resp.StatusCode)
	}
	if e, ok := w.catalog.Get("/v1/models"); !ok || !strings.Contains(string(e.Body), "qwen-image-edit") {
		t.Fatalf("LiteLLM model list not captured: %s", e.Body)
	}
}

func TestLoadConfigV1(t *testing.T) {
	base := func(t *testing.T) {
		t.Setenv("WAKER_TARGET_HOST", "192.168.1.225")
		t.Setenv("WAKER_MAC", "aa:bb:cc:dd:ee:ff")
		t.Setenv("WAKER_TARGET_PORT", "")
		t.Setenv("WAKER_V1_TARGET_PORT", "")
		t.Setenv("WAKER_V1_UPSTREAM_KEY", "")
	}

	t.Run("unset keeps everything on Ollama", func(t *testing.T) {
		base(t)
		cfg, err := loadConfig()
		if err != nil {
			t.Fatal(err)
		}
		if cfg.V1Split() {
			t.Fatal("split without WAKER_V1_TARGET_PORT")
		}
		for _, p := range []string{"/v1/chat/completions", "/v1/images/edits", "/api/chat"} {
			if got := cfg.UpstreamAddr(p); got != "192.168.1.225:11434" {
				t.Fatalf("%s -> %s", p, got)
			}
		}
	})

	t.Run("port and key split /v1", func(t *testing.T) {
		base(t)
		t.Setenv("WAKER_V1_TARGET_PORT", "4000")
		t.Setenv("WAKER_V1_UPSTREAM_KEY", "sk-test")
		cfg, err := loadConfig()
		if err != nil {
			t.Fatal(err)
		}
		if cfg.V1UpstreamKey != "sk-test" {
			t.Fatalf("key %q", cfg.V1UpstreamKey)
		}
		want := map[string]string{
			"/v1":                    "192.168.1.225:4000",
			"/v1/models":             "192.168.1.225:4000",
			"/v1/images/generations": "192.168.1.225:4000",
			"/api/tags":              "192.168.1.225:11434",
			"/v1beta/x":              "192.168.1.225:11434",
			"/":                      "192.168.1.225:11434",
		}
		for p, addr := range want {
			if got := cfg.UpstreamAddr(p); got != addr {
				t.Fatalf("%s -> %s, want %s", p, got, addr)
			}
		}
		if cfg.TargetAddr() != "192.168.1.225:11434" {
			t.Fatalf("probe moved off Ollama: %s", cfg.TargetAddr())
		}
	})

	t.Run("key without port is an error", func(t *testing.T) {
		base(t)
		t.Setenv("WAKER_V1_UPSTREAM_KEY", "sk-test")
		if _, err := loadConfig(); err == nil {
			t.Fatal("accepted WAKER_V1_UPSTREAM_KEY without WAKER_V1_TARGET_PORT")
		}
	})

	t.Run("bad port is an error", func(t *testing.T) {
		base(t)
		t.Setenv("WAKER_V1_TARGET_PORT", "70000")
		if _, err := loadConfig(); err == nil {
			t.Fatal("accepted port 70000")
		}
	})
}
