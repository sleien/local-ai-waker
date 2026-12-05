package main

import (
	"fmt"
	"net"
	"os"
	"strconv"
	"strings"
	"time"
)

// Config holds everything the waker needs, sourced from environment variables.
type Config struct {
	Listen      string // proxy listener: OpenAI and Ollama API clients
	AdminListen string // internal listener: status and wake button

	TargetHost string // workstation address
	TargetPort int    // Ollama port on the workstation, also the online probe

	// Optional second upstream on the same workstation for /v1/* (LiteLLM).
	// 0 keeps /v1 on Ollama, exactly like before.
	V1TargetPort  int
	V1UpstreamKey string // bearer key the /v1 upstream expects, injected on forward

	MAC        net.HardwareAddr
	WOLTargets []string // pre-built "host:port" list for the magic packets
	WOLRelay   string   // unix socket of the relay; empty sends the packets directly

	WakeTimeout   time.Duration // give up if the box is not up by then
	ProbeInterval time.Duration // TCP probe cadence while waking
	ProbeTimeout  time.Duration // per-probe dial timeout
	WOLRepeat     time.Duration // resend the magic packet this often

	CatalogFile    string
	CatalogRefresh time.Duration // how often to re-read the model list while online

	APIKeys    []string // bearer tokens for the proxy
	AdminToken string   // optional token for the admin listener
}

func loadConfig() (Config, error) {
	c := Config{
		Listen:      env("WAKER_LISTEN", ":8080"),
		AdminListen: env("WAKER_ADMIN_LISTEN", ":8081"),
		TargetHost:  env("WAKER_TARGET_HOST", ""),
		CatalogFile: env("WAKER_CATALOG_FILE", "/data/catalog.json"),
		WOLRelay:    env("WAKER_WOL_RELAY", ""),
		APIKeys:     splitList(env("WAKER_API_KEY", "")),
		AdminToken:  env("WAKER_ADMIN_TOKEN", ""),

		V1UpstreamKey: env("WAKER_V1_UPSTREAM_KEY", ""),
	}
	if len(c.APIKeys) == 0 {
		c.APIKeys = splitList(env("WAKER_API_KEYS", ""))
	}

	if c.TargetHost == "" {
		return c, fmt.Errorf("WAKER_TARGET_HOST is required")
	}

	var err error
	if c.TargetPort, err = envInt("WAKER_TARGET_PORT", 11434); err != nil {
		return c, err
	}
	if c.V1TargetPort, err = envInt("WAKER_V1_TARGET_PORT", 0); err != nil {
		return c, err
	}
	if c.V1TargetPort < 0 || c.V1TargetPort > 65535 {
		return c, fmt.Errorf("WAKER_V1_TARGET_PORT: %d out of range", c.V1TargetPort)
	}
	if c.V1UpstreamKey != "" && c.V1TargetPort == 0 {
		// The key belongs to LiteLLM; sending it to Ollama would leak it into its logs.
		return c, fmt.Errorf("WAKER_V1_UPSTREAM_KEY needs WAKER_V1_TARGET_PORT")
	}
	if c.MAC, err = net.ParseMAC(env("WAKER_MAC", "")); err != nil {
		return c, fmt.Errorf("WAKER_MAC: %w", err)
	}
	if c.WakeTimeout, err = envDur("WAKER_WAKE_TIMEOUT", 3*time.Minute); err != nil {
		return c, err
	}
	if c.ProbeInterval, err = envDur("WAKER_PROBE_INTERVAL", 2*time.Second); err != nil {
		return c, err
	}
	if c.ProbeTimeout, err = envDur("WAKER_PROBE_TIMEOUT", 2*time.Second); err != nil {
		return c, err
	}
	if c.WOLRepeat, err = envDur("WAKER_WOL_REPEAT", 15*time.Second); err != nil {
		return c, err
	}
	if c.CatalogRefresh, err = envDur("WAKER_CATALOG_REFRESH", 5*time.Minute); err != nil {
		return c, err
	}

	// Magic packets go to every broadcast address x every port. Unicast
	// addresses work too (useful when a static ARP entry exists).
	hosts := splitList(env("WAKER_WOL_TARGETS", "255.255.255.255"))
	ports := splitList(env("WAKER_WOL_PORTS", "9,7"))
	if len(hosts) == 0 || len(ports) == 0 {
		return c, fmt.Errorf("WAKER_WOL_TARGETS and WAKER_WOL_PORTS must not be empty")
	}
	for _, h := range hosts {
		for _, p := range ports {
			c.WOLTargets = append(c.WOLTargets, net.JoinHostPort(h, p))
		}
	}
	return c, nil
}

func (c Config) TargetAddr() string {
	return net.JoinHostPort(c.TargetHost, strconv.Itoa(c.TargetPort))
}

// V1Split reports whether /v1/* goes to its own upstream (LiteLLM).
func (c Config) V1Split() bool {
	return c.V1TargetPort > 0
}

// V1Addr is the upstream for /v1/*: LiteLLM when configured, else Ollama.
func (c Config) V1Addr() string {
	if !c.V1Split() {
		return c.TargetAddr()
	}
	return net.JoinHostPort(c.TargetHost, strconv.Itoa(c.V1TargetPort))
}

// isV1Path matches the OpenAI-style routes that move to LiteLLM.
func isV1Path(path string) bool {
	return path == "/v1" || strings.HasPrefix(path, "/v1/")
}

// UpstreamAddr picks the workstation port a request path is forwarded to.
func (c Config) UpstreamAddr(path string) string {
	if c.V1Split() && isV1Path(path) {
		return c.V1Addr()
	}
	return c.TargetAddr()
}

func env(key, def string) string {
	if v, ok := os.LookupEnv(key); ok && strings.TrimSpace(v) != "" {
		return strings.TrimSpace(v)
	}
	return def
}

func envInt(key string, def int) (int, error) {
	raw := env(key, "")
	if raw == "" {
		return def, nil
	}
	v, err := strconv.Atoi(raw)
	if err != nil {
		return 0, fmt.Errorf("%s: %w", key, err)
	}
	return v, nil
}

func envDur(key string, def time.Duration) (time.Duration, error) {
	raw := env(key, "")
	if raw == "" {
		return def, nil
	}
	v, err := time.ParseDuration(raw)
	if err != nil {
		return 0, fmt.Errorf("%s: %w", key, err)
	}
	return v, nil
}

func splitList(raw string) []string {
	var out []string
	for _, part := range strings.Split(raw, ",") {
		if p := strings.TrimSpace(part); p != "" {
			out = append(out, p)
		}
	}
	return out
}
