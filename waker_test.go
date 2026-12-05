package main

import (
	"encoding/json"
	"net"
	"net/http"
	"net/http/httptest"
	"strconv"
	"testing"
	"time"
)

func TestWakerAwakeSinceTracking(t *testing.T) {
	ln, err := net.Listen("tcp", "127.0.0.1:0")
	if err != nil {
		t.Fatalf("listen: %v", err)
	}
	defer ln.Close()

	host, portStr, err := net.SplitHostPort(ln.Addr().String())
	if err != nil {
		t.Fatalf("split host port: %v", err)
	}
	port, _ := strconv.Atoi(portStr)

	cfg := Config{
		TargetHost:    host,
		TargetPort:    port,
		ProbeTimeout:  100 * time.Millisecond,
		ProbeInterval: 50 * time.Millisecond,
	}
	waker := newWaker(cfg, nil)

	// Initially offline because listener does not accept connections yet?
	// Actually ln is open, so dialing succeeds.
	if !waker.Online() {
		t.Fatal("expected waker to be online")
	}

	waking, _, awakeSince1 := waker.Status()
	if waking {
		t.Fatal("expected waking to be false")
	}
	if awakeSince1.IsZero() {
		t.Fatal("expected awakeSince to be non-zero after successful Online()")
	}

	// Wait a bit and call Online() again. awakeSince should not change.
	time.Sleep(20 * time.Millisecond)
	if !waker.Online() {
		t.Fatal("expected waker to stay online")
	}

	_, _, awakeSince2 := waker.Status()
	if !awakeSince1.Equal(awakeSince2) {
		t.Fatalf("expected awakeSince to remain unchanged, got %v and %v", awakeSince1, awakeSince2)
	}

	// Close listener so that dial fails.
	_ = ln.Close()

	if waker.Online() {
		t.Fatal("expected waker to be offline after listener closed")
	}

	_, _, awakeSince3 := waker.Status()
	if !awakeSince3.IsZero() {
		t.Fatalf("expected awakeSince to be reset to zero, got %v", awakeSince3)
	}
}

func TestHandleStatusAwakeSinceJSON(t *testing.T) {
	ln, err := net.Listen("tcp", "127.0.0.1:0")
	if err != nil {
		t.Fatalf("listen: %v", err)
	}
	defer ln.Close()

	host, portStr, _ := net.SplitHostPort(ln.Addr().String())
	port, _ := strconv.Atoi(portStr)

	cfg := Config{
		TargetHost:   host,
		TargetPort:   port,
		ProbeTimeout: 100 * time.Millisecond,
		MAC:          net.HardwareAddr{0x00, 0x11, 0x22, 0x33, 0x44, 0x55},
	}
	waker := newWaker(cfg, nil)

	// Online status check
	req := httptest.NewRequest(http.MethodGet, "/status", nil)
	rec := httptest.NewRecorder()
	waker.handleStatus(rec, req)

	if rec.Code != http.StatusOK {
		t.Fatalf("expected 200 OK, got %d", rec.Code)
	}

	var onlineResp map[string]any
	if err := json.Unmarshal(rec.Body.Bytes(), &onlineResp); err != nil {
		t.Fatalf("unmarshal json: %v", err)
	}

	if onlineResp["online"] != true {
		t.Fatalf("expected online: true, got %v", onlineResp["online"])
	}
	awakeSinceVal, ok := onlineResp["awake_since"]
	if !ok || awakeSinceVal == nil || awakeSinceVal == "" {
		t.Fatalf("expected awake_since in response, got %v", onlineResp)
	}

	// Now close listener and test offline response
	_ = ln.Close()

	recOffline := httptest.NewRecorder()
	waker.handleStatus(recOffline, req)

	var offlineResp map[string]any
	if err := json.Unmarshal(recOffline.Body.Bytes(), &offlineResp); err != nil {
		t.Fatalf("unmarshal json: %v", err)
	}

	if offlineResp["online"] != false {
		t.Fatalf("expected online: false, got %v", offlineResp["online"])
	}
	if _, ok := offlineResp["awake_since"]; ok {
		t.Fatalf("expected awake_since to be omitted when offline, got %v", offlineResp["awake_since"])
	}
}
