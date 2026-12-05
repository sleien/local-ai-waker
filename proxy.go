package main

import (
	"context"
	"crypto/subtle"
	"fmt"
	"log"
	"net"
	"net/http"
	"net/http/httputil"
	"net/url"
	"strconv"
	"strings"
	"time"
)

type ctxKey string

const ctxColdStart ctxKey = "waker.cold"

// proxyHandler forwards requests to the workstation, waking the machine first
// when it is powered off. Everything goes to Ollama, unless WAKER_V1_TARGET_PORT
// is set: then /v1/* goes to LiteLLM on that port, with LiteLLM's own key.
func (w *Waker) proxyHandler() http.Handler {
	transport := &http.Transport{
		DialContext: (&net.Dialer{
			Timeout:   10 * time.Second,
			KeepAlive: 30 * time.Second,
		}).DialContext,
		// Loading a 20 GB model from NVMe into VRAM takes a while; the
		// first response header can be minutes out on a cold model.
		ResponseHeaderTimeout: 15 * time.Minute,
		IdleConnTimeout:       90 * time.Second,
		ExpectContinueTimeout: time.Second,
		MaxIdleConnsPerHost:   8,
	}

	ollama := w.newUpstreamProxy(w.cfg.TargetAddr(), "", transport)
	v1 := ollama
	if w.cfg.V1Split() {
		v1 = w.newUpstreamProxy(w.cfg.V1Addr(), w.cfg.V1UpstreamKey, transport)
	}

	return http.HandlerFunc(func(rw http.ResponseWriter, r *http.Request) {
		if w.serveDiscovery(rw, r) {
			return
		}

		split := w.cfg.V1Split() && isV1Path(r.URL.Path)

		wakeCtx, cancel := context.WithTimeout(r.Context(), w.cfg.WakeTimeout+30*time.Second)
		cold, err := w.EnsureOnline(wakeCtx)
		if err == nil && cold && split {
			// Online means Ollama answers. After a full boot LiteLLM can still be
			// importing its dependencies, so give it the rest of the wake budget.
			err = w.waitForPort(wakeCtx, w.cfg.V1Addr())
		}
		cancel()
		if err != nil {
			log.Printf("proxy: wake failed for %s %s: %v", r.Method, r.URL.Path, err)
			rw.Header().Set("Retry-After", strconv.Itoa(int(w.cfg.WakeTimeout.Seconds())))
			writeAPIError(rw, r, http.StatusServiceUnavailable, "workstation unavailable: "+err.Error(), "server_error", "workstation_unavailable")
			return
		}
		// The proxied request itself stays untimed: generation can be long.
		r = r.WithContext(context.WithValue(r.Context(), ctxColdStart, cold))
		if split {
			v1.ServeHTTP(rw, r)
			return
		}
		ollama.ServeHTTP(rw, r)
	})
}

// newUpstreamProxy builds the reverse proxy for one port on the workstation.
// A non-empty upstreamKey replaces whatever credentials the client sent.
func (w *Waker) newUpstreamProxy(addr, upstreamKey string, transport http.RoundTripper) *httputil.ReverseProxy {
	rp := httputil.NewSingleHostReverseProxy(&url.URL{Scheme: "http", Host: addr})
	director := rp.Director
	rp.Director = func(req *http.Request) {
		director(req)
		switch {
		case upstreamKey != "":
			// The client's key belongs to the waker, the upstream wants its own.
			req.Header.Del("X-Api-Key")
			req.Header.Set("Authorization", "Bearer "+upstreamKey)
		case len(w.cfg.APIKeys) > 0:
			// The key authenticates against the waker; keep it out of upstream logs.
			req.Header.Del("Authorization")
			req.Header.Del("X-Api-Key")
		}
	}
	// -1 flushes immediately, which is what token streaming needs.
	rp.FlushInterval = -1
	rp.Transport = transport
	rp.ErrorHandler = func(rw http.ResponseWriter, r *http.Request, err error) {
		log.Printf("proxy: %s %s -> %s: %v", r.Method, r.URL.Path, addr, err)
		writeAPIError(rw, r, http.StatusBadGateway, "upstream error: "+err.Error(), "server_error", "upstream_error")
	}
	rp.ModifyResponse = func(resp *http.Response) error {
		if cold, _ := resp.Request.Context().Value(ctxColdStart).(bool); cold {
			resp.Header.Set("X-Waker-Cold-Start", "1")
		}
		return w.captureDiscovery(resp)
	}
	return rp
}

// waitForPort blocks until addr accepts TCP connections or ctx ends.
func (w *Waker) waitForPort(ctx context.Context, addr string) error {
	for {
		conn, err := net.DialTimeout("tcp", addr, w.cfg.ProbeTimeout)
		if err == nil {
			_ = conn.Close()
			return nil
		}
		select {
		case <-ctx.Done():
			return fmt.Errorf("%s did not answer after wake: %w", addr, ctx.Err())
		case <-time.After(w.cfg.ProbeInterval):
		}
	}
}

// apiKeyGuard protects the LAN listener when WAKER_API_KEY is set. Without a
// key the endpoint is open, which is fine for a trusted VLAN but not for
// anything published through Traefik.
func (w *Waker) apiKeyGuard(next http.Handler) http.Handler {
	if len(w.cfg.APIKeys) == 0 {
		return next
	}
	return http.HandlerFunc(func(rw http.ResponseWriter, r *http.Request) {
		token := bearerToken(r)
		apiKey := r.Header.Get("X-Api-Key")
		matched := false
		for _, key := range w.cfg.APIKeys {
			if tokenMatches(key, token, apiKey) {
				matched = true
				break
			}
		}
		if !matched {
			writeAPIError(rw, r, http.StatusUnauthorized, "invalid or missing API key", "invalid_request_error", "invalid_api_key")
			return
		}
		next.ServeHTTP(rw, r)
	})
}

// writeAPIError answers in the shape the caller's client library parses:
// OpenAI's error object under /v1, Ollama's {"error": "..."} everywhere else.
// An empty code is sent as null, like Ollama does.
func writeAPIError(rw http.ResponseWriter, r *http.Request, status int, message, errType, code string) {
	if strings.HasPrefix(r.URL.Path, "/v1/") {
		var codeField any
		if code != "" {
			codeField = code
		}
		writeJSON(rw, status, map[string]any{
			"error": map[string]any{"message": message, "type": errType, "param": nil, "code": codeField},
		})
		return
	}
	writeJSON(rw, status, map[string]string{"error": message})
}

func bearerToken(r *http.Request) string {
	auth := r.Header.Get("Authorization")
	if len(auth) > 7 && strings.EqualFold(auth[:7], "bearer ") {
		return strings.TrimSpace(auth[7:])
	}
	return ""
}

func tokenMatches(want string, candidates ...string) bool {
	for _, got := range candidates {
		if got != "" && subtle.ConstantTimeCompare([]byte(want), []byte(got)) == 1 {
			return true
		}
	}
	return false
}
