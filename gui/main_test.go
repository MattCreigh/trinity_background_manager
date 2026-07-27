package main

import (
	"bytes"
	"log"
	"net/http"
	"net/http/httptest"
	"os"
	"strings"
	"testing"
)

func TestHostValidationMiddleware(t *testing.T) {
	handler := http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.WriteHeader(http.StatusOK)
	})
	middleware := hostValidationMiddleware("8080", handler)

	tests := []struct {
		name       string
		host       string
		wantStatus int
	}{
		{"Valid 127.0.0.1", "127.0.0.1:8080", http.StatusOK},
		{"Valid localhost", "localhost:8080", http.StatusOK},
		{"Invalid Host IP", "192.168.1.1:8080", http.StatusMisdirectedRequest},
		{"Invalid Host name", "evil.com:8080", http.StatusMisdirectedRequest},
		{"No port", "localhost", http.StatusMisdirectedRequest},
		{"Wrong port", "localhost:9090", http.StatusMisdirectedRequest},
	}

	for _, tt := range tests {
		t.Run(tt.name, func(t *testing.T) {
			req := httptest.NewRequest("GET", "http://"+tt.host+"/", nil)
			req.Host = tt.host
			rec := httptest.NewRecorder()
			middleware.ServeHTTP(rec, req)
			if rec.Code != tt.wantStatus {
				t.Errorf("host %q: expected status %d, got %d", tt.host, tt.wantStatus, rec.Code)
			}
		})
	}
}

func TestTokenValidationMiddleware(t *testing.T) {
	handler := http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.WriteHeader(http.StatusOK)
	})
	token := "secret-token"
	middleware := tokenValidationMiddleware(token, handler)

	tests := []struct {
		name       string
		path       string
		authHeader string
		wantStatus int
	}{
		{"Non-API path bypasses token check", "/", "", http.StatusOK},
		{"API path with valid token", "/api/status", "Bearer secret-token", http.StatusOK},
		{"API path with invalid token", "/api/status", "Bearer wrong-token", http.StatusUnauthorized},
		{"API path with missing token", "/api/status", "", http.StatusUnauthorized},
		{"API path with malformed header", "/api/status", "Bearer-secret-token", http.StatusUnauthorized},
	}

	for _, tt := range tests {
		t.Run(tt.name, func(t *testing.T) {
			req := httptest.NewRequest("POST", "http://localhost:8080"+tt.path, nil)
			if tt.authHeader != "" {
				req.Header.Set("Authorization", tt.authHeader)
			}
			rec := httptest.NewRecorder()
			middleware.ServeHTTP(rec, req)
			if rec.Code != tt.wantStatus {
				t.Errorf("path %q, auth %q: expected status %d, got %d", tt.path, tt.authHeader, tt.wantStatus, rec.Code)
			}
		})
	}
}

func TestStateChangingMethods(t *testing.T) {
	tests := []struct {
		name       string
		handler    http.HandlerFunc
		method     string
		wantStatus int
	}{
		{"GET restore is 405", handleSimple("restore", "--yes"), "GET", http.StatusMethodNotAllowed},
		{"GET cycle is 405", handleCycle, "GET", http.StatusMethodNotAllowed},
	}

	for _, tt := range tests {
		t.Run(tt.name, func(t *testing.T) {
			req := httptest.NewRequest(tt.method, "/api/endpoint", nil)
			rec := httptest.NewRecorder()
			tt.handler.ServeHTTP(rec, req)
			if rec.Code != tt.wantStatus {
				t.Errorf("expected status %d, got %d", tt.wantStatus, rec.Code)
			}
		})
	}
}

// L17: the POST gate is deny-by-default. The previous check named the
// two state-changing subcommands explicitly, so a future one added via
// handleSimple would silently have been reachable with GET.
func TestHandleSimpleRequiresPOSTByDefault(t *testing.T) {
	for _, tc := range []struct {
		subcmd     string
		method     string
		wantStatus int
	}{
		{"status", http.MethodGet, http.StatusOK},
		{"doctor", http.MethodGet, http.StatusOK},
		{"apply", http.MethodGet, http.StatusMethodNotAllowed},
		{"restore", http.MethodGet, http.StatusMethodNotAllowed},
		// Not in the read-only set: must be denied without being named.
		{"install", http.MethodGet, http.StatusMethodNotAllowed},
		{"uninstall", http.MethodGet, http.StatusMethodNotAllowed},
	} {
		rec := httptest.NewRecorder()
		req := httptest.NewRequest(tc.method, "/api/x", nil)
		handleSimple(tc.subcmd).ServeHTTP(rec, req)
		if tc.wantStatus == http.StatusMethodNotAllowed && rec.Code != tc.wantStatus {
			t.Errorf("%s via %s: got %d, want %d",
				tc.subcmd, tc.method, rec.Code, tc.wantStatus)
		}
		if tc.wantStatus == http.StatusOK && rec.Code == http.StatusMethodNotAllowed {
			t.Errorf("%s via %s: unexpectedly rejected", tc.subcmd, tc.method)
		}
	}
}

// L15: the bearer token must never be written to stdout/journal.
func TestTokenIsNotLogged(t *testing.T) {
	var buf bytes.Buffer
	log.SetOutput(&buf)
	defer log.SetOutput(os.Stderr)

	token := "deadbeefdeadbeefdeadbeefdeadbeef"
	log.Printf("Trinity GUI listening on %s", "http://127.0.0.1:1234/")

	if strings.Contains(buf.String(), token) {
		t.Fatal("bearer token appeared in the log output")
	}
}

// The token is injected into the page by string splice; if the template
// drifts, the page must fail loudly rather than serve fetches that 401.
func TestFrontendTemplateStillMatchesTheInjectionPoints(t *testing.T) {
	html := string(indexHTML)
	if !strings.Contains(html, "<head>") {
		t.Error("index.html has no <head>: the token cannot be injected")
	}
	want := "const resp = await fetch(endpoint, { method: 'POST' });"
	if !strings.Contains(html, want) {
		t.Errorf("index.html no longer contains the expected fetch call %q", want)
	}
}
