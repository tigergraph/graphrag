package routes

import (
	"bytes"
	"chat-history/structs"
	"encoding/base64"
	"encoding/json"
	"errors"
	"net/http"
	"net/http/httptest"
	"os"
	"strings"
	"sync/atomic"
	"testing"
	"time"

	"github.com/google/uuid"
)

// TigerGraph as the route tests see it: these sign-ins are valid.
var fakeSignIns = map[string]Caller{
	"Basic " + base64.StdEncoding.EncodeToString([]byte(USER+":"+PASS)):                {Name: USER},
	"Basic " + base64.StdEncoding.EncodeToString([]byte("asdf:"+PASS)):                 {Name: "asdf"},
	"Basic " + base64.StdEncoding.EncodeToString([]byte("__GSQL__secret:jorg-secret")): {Name: "Jörg"},
	"Basic " + base64.StdEncoding.EncodeToString([]byte("Miss_Take:"+PASS)):            {Name: "Miss_Take"},
	"Bearer anna-token":  {Name: "anna", Roles: []string{"globalobserver"}},
	"Bearer admin-token": {Name: "admin", Roles: []string{"superuser"}},
}

var fakeLookups atomic.Int64

func fakeTigerGraph(authorization string) (Caller, error) {
	fakeLookups.Add(1)
	if c, ok := fakeSignIns[authorization]; ok {
		return c, nil
	}
	return Caller{}, errUnauthorized
}

func TestMain(m *testing.M) {
	lookupCaller = fakeTigerGraph
	Configure("http://tigergraph", "14240", 0)
	os.Exit(m.Run())
}

func call(t *testing.T, handler http.HandlerFunc, pattern, method, target, authorization string, body []byte) *httptest.ResponseRecorder {
	t.Helper()
	mux := http.NewServeMux()
	mux.HandleFunc(pattern, handler)
	req := httptest.NewRequest(method, target, bytes.NewReader(body))
	if authorization != "" {
		req.Header.Set("Authorization", authorization)
	}
	resp := httptest.NewRecorder()
	mux.ServeHTTP(resp, req)
	return resp
}

func basic(user, pass string) string {
	return "Basic " + base64.StdEncoding.EncodeToString([]byte(user+":"+pass))
}

func TestParseCallerSuperuserSeesEveryUser(t *testing.T) {
	out := "  - Name: tigergraph\n    - Global Roles: superuser\n" +
		"  * - Name: anna\n    - Global Roles: globalobserver, globaldesigner\n" +
		"  - Name: bob\n    - Global Roles: superuser\n"
	name, roles := parseCaller(out)
	if name != "anna" || strings.Join(roles, ",") != "globalobserver,globaldesigner" {
		t.Fatalf("got %q %v", name, roles)
	}
}

func TestParseCallerOrdinaryUserSeesOneBlock(t *testing.T) {
	// SHOW USER of a user with a graph role only, as TigerGraph 4.3 prints it.
	out := "  - Name: anna\n    - Graph 'Sales' Roles: admin\n    - Disabled: false\n"
	if name, roles := parseCaller(out); name != "anna" || len(roles) != 0 {
		t.Fatalf("got %q %v", name, roles)
	}
}

func TestParseCallerSeveralUnmarkedBlocksIsUnknown(t *testing.T) {
	out := "  - Name: anna\n  - Name: bob\n"
	if name, _ := parseCaller(out); name != "" {
		t.Fatalf("got %q", name)
	}
}

func TestWrongPasswordIsRefused(t *testing.T) {
	setupDB(t, true)
	for _, tc := range []struct{ method, pattern, target string }{
		{http.MethodGet, "GET /user/{userId}", "/user/" + USER},
		{http.MethodGet, "GET /conversation/{conversationId}", "/conversation/" + CONVO_ID},
		{http.MethodDelete, "DELETE /conversation/{conversationId}", "/conversation/" + CONVO_ID},
	} {
		handler := map[string]http.HandlerFunc{
			"GET /user/{userId}":                    GetUserConversations,
			"GET /conversation/{conversationId}":    GetConversation,
			"DELETE /conversation/{conversationId}": DeleteConversation,
		}[tc.pattern]
		resp := call(t, handler, tc.pattern, tc.method, tc.target, basic(USER, "not-the-password"), nil)
		if resp.Code != http.StatusUnauthorized {
			t.Errorf("%s %s with a wrong password: %d, want 401", tc.method, tc.target, resp.Code)
		}
	}
	msg, _ := json.Marshal(structs.Message{ConversationId: uuid.New(), MessageId: uuid.New(), Content: "x", Role: structs.UserRole})
	resp := call(t, UpdateConversation, "POST /conversation", http.MethodPost, "/conversation", basic(USER, "wrong"), msg)
	if resp.Code != http.StatusUnauthorized {
		t.Errorf("POST /conversation with a wrong password: %d, want 401", resp.Code)
	}
	resp = call(t, ListMessages([]string{"superuser"}), "GET /messages", http.MethodGet, "/messages", basic(USER, "wrong"), nil)
	if resp.Code != http.StatusUnauthorized {
		t.Errorf("GET /messages with a wrong password: %d, want 401", resp.Code)
	}
}

func TestConversationsBelongToTheUserTigerGraphNames(t *testing.T) {
	// A secret sign-in sends the shared name __GSQL__secret; the
	// conversation is stored under the secret's owner.
	setupDB(t, false)
	convo := uuid.New()
	msg, _ := json.Marshal(structs.Message{ConversationId: convo, MessageId: uuid.New(), Content: "hello", Role: structs.UserRole})
	secret := basic("__GSQL__secret", "jorg-secret")
	if resp := call(t, UpdateConversation, "POST /conversation", http.MethodPost, "/conversation", secret, msg); resp.Code != http.StatusOK {
		t.Fatalf("save: %d %s", resp.Code, resp.Body.String())
	}
	resp := call(t, GetUserConversations, "GET /user/{userId}", http.MethodGet, "/user/Jörg", secret, nil)
	if resp.Code != http.StatusOK || !strings.Contains(resp.Body.String(), convo.String()) {
		t.Fatalf("Jörg's list: %d %s", resp.Code, resp.Body.String())
	}
	if resp := call(t, GetUserConversations, "GET /user/{userId}", http.MethodGet, "/user/__GSQL__secret", secret, nil); resp.Code != http.StatusForbidden {
		t.Fatalf("the shared name's list: %d, want 403", resp.Code)
	}
	// Another user, with a token, does not see it.
	if resp := call(t, GetConversation, "GET /conversation/{conversationId}", http.MethodGet, "/conversation/"+convo.String(), "Bearer anna-token", nil); strings.Contains(resp.Body.String(), "hello") {
		t.Fatalf("anna read Jörg's conversation: %s", resp.Body.String())
	}
}

func TestAdminRoutesUseTheVerifiedRoles(t *testing.T) {
	setupDB(t, false)
	if resp := call(t, ListMessages([]string{"superuser"}), "GET /messages", http.MethodGet, "/messages", "Bearer anna-token", nil); resp.Code != http.StatusForbidden {
		t.Fatalf("ordinary user: %d, want 403", resp.Code)
	}
	if resp := call(t, ListMessages([]string{"superuser"}), "GET /messages", http.MethodGet, "/messages", "Bearer admin-token", nil); resp.Code != http.StatusOK {
		t.Fatalf("superuser: %d %s", resp.Code, resp.Body.String())
	}
}

func TestTigerGraphUnavailableIs503(t *testing.T) {
	setupDB(t, false)
	lookupCaller = func(string) (Caller, error) { return Caller{}, errors.New("connection refused") }
	defer func() { lookupCaller = fakeTigerGraph }()
	if resp := call(t, GetUserConversations, "GET /user/{userId}", http.MethodGet, "/user/"+USER, basic(USER, PASS), nil); resp.Code != http.StatusServiceUnavailable {
		t.Fatalf("got %d, want 503", resp.Code)
	}
}

func TestMissingOrUnknownSchemeIs401(t *testing.T) {
	setupDB(t, false)
	for _, header := range []string{"", "Digest abc", "Basic ", "Bearer"} {
		if resp := call(t, GetUserConversations, "GET /user/{userId}", http.MethodGet, "/user/"+USER, header, nil); resp.Code != http.StatusUnauthorized {
			t.Errorf("header %q: %d, want 401", header, resp.Code)
		}
	}
}

func TestVerifiedCallersAreCached(t *testing.T) {
	setupDB(t, false)
	defer Configure("http://tigergraph", "14240", 0)
	for _, tc := range []struct {
		ttl  time.Duration
		want int64
	}{{time.Minute, 1}, {0, 3}} {
		Configure("http://tigergraph", "14240", tc.ttl)
		before := fakeLookups.Load()
		for i := 0; i < 3; i++ {
			call(t, GetUserConversations, "GET /user/{userId}", http.MethodGet, "/user/"+USER, basic(USER, PASS), nil)
		}
		if got := fakeLookups.Load() - before; got != tc.want {
			t.Errorf("cache %v: %d TigerGraph lookups for 3 requests, want %d", tc.ttl, got, tc.want)
		}
	}
	// A refused sign-in is never cached.
	Configure("http://tigergraph", "14240", time.Minute)
	before := fakeLookups.Load()
	for i := 0; i < 2; i++ {
		call(t, GetUserConversations, "GET /user/{userId}", http.MethodGet, "/user/"+USER, basic(USER, "wrong"), nil)
	}
	if got := fakeLookups.Load() - before; got != 2 {
		t.Errorf("refused sign-ins: %d lookups, want 2", got)
	}
}

func TestExecuteGSQLAsSendsTheCallersHeader(t *testing.T) {
	var seen string
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		seen = r.Header.Get("Authorization")
		if seen != "Bearer good" {
			w.WriteHeader(http.StatusUnauthorized)
			return
		}
		w.Write([]byte("  - Name: anna\n"))
	}))
	defer srv.Close()
	i := strings.LastIndex(srv.URL, ":")
	host, port := srv.URL[:i], srv.URL[i+1:]
	if out, err := executeGSQLAs(host, "Bearer good", "SHOW USER", port); err != nil || !strings.Contains(out, "anna") || seen != "Bearer good" {
		t.Fatalf("out %q err %v header %q", out, err, seen)
	}
	if _, err := executeGSQLAs(host, "Bearer bad", "SHOW USER", port); !errors.Is(err, errUnauthorized) {
		t.Fatalf("refused sign-in: %v", err)
	}
}
