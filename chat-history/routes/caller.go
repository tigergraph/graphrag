package routes

import (
	"crypto/sha256"
	"errors"
	"log"
	"net/http"
	"regexp"
	"strings"
	"sync"
	"time"
)

// Caller is the TigerGraph user who sent a request, as TigerGraph reports it.
type Caller struct {
	Name  string
	Roles []string
}

var (
	tgHostname string
	tgGsPort   string

	// lookupCaller asks TigerGraph who signed in with ``authorization``.
	// Tests replace it.
	lookupCaller = tigerGraphCaller

	callers = &callerCache{ttl: 60 * time.Second, entries: map[[32]byte]cachedCaller{}}
)

// Configure sets the TigerGraph server that verifies callers and how long a
// verified caller is remembered (0: verify every request).
func Configure(hostname, gsPort string, cacheFor time.Duration) {
	tgHostname, tgGsPort = hostname, gsPort
	callers.reset(cacheFor)
}

type cachedCaller struct {
	caller  Caller
	expires time.Time
}

type callerCache struct {
	mu      sync.Mutex
	ttl     time.Duration
	entries map[[32]byte]cachedCaller
}

func (c *callerCache) reset(ttl time.Duration) {
	c.mu.Lock()
	defer c.mu.Unlock()
	c.ttl = ttl
	c.entries = map[[32]byte]cachedCaller{}
}

func (c *callerCache) get(key [32]byte) (Caller, bool) {
	c.mu.Lock()
	defer c.mu.Unlock()
	e, ok := c.entries[key]
	if !ok || time.Now().After(e.expires) {
		delete(c.entries, key)
		return Caller{}, false
	}
	return e.caller, true
}

func (c *callerCache) put(key [32]byte, caller Caller) {
	c.mu.Lock()
	defer c.mu.Unlock()
	if c.ttl <= 0 {
		return
	}
	now := time.Now()
	for k, e := range c.entries {
		if now.After(e.expires) {
			delete(c.entries, k)
		}
	}
	c.entries[key] = cachedCaller{caller: caller, expires: now.Add(c.ttl)}
}

// verifyCaller returns the TigerGraph user of the request. The request's own
// Authorization header (a password, a secret or an API token) is sent to
// TigerGraph with SHOW USER, so a user name without its password is refused.
// It writes the error response and returns false when the caller is not
// verified: 401 for a sign-in that TigerGraph refuses, 503 when TigerGraph
// cannot be asked.
func verifyCaller(w http.ResponseWriter, r *http.Request) (Caller, bool) {
	authorization, ok := normalizedAuthorization(r.Header.Get("Authorization"))
	if !ok {
		writeReason(w, http.StatusUnauthorized, "missing Authorization header")
		return Caller{}, false
	}
	// The key holds the server too: a cached caller must not outlive a
	// change of TigerGraph server in the configuration.
	key := sha256.Sum256([]byte(tgHostname + "\n" + tgGsPort + "\n" + authorization))
	if caller, ok := callers.get(key); ok {
		return caller, true
	}
	caller, err := lookupCaller(authorization)
	if err != nil {
		if errors.Is(err, errUnauthorized) {
			writeReason(w, http.StatusUnauthorized, "failed to verify the user")
		} else {
			log.Printf("could not verify the caller with TigerGraph: %v", err)
			writeReason(w, http.StatusServiceUnavailable, "TigerGraph is not available to verify the user")
		}
		return Caller{}, false
	}
	if caller.Name == "" {
		writeReason(w, http.StatusUnauthorized, "failed to verify the user")
		return Caller{}, false
	}
	callers.put(key, caller)
	return caller, true
}

// normalizedAuthorization accepts "Basic <credentials>" and
// "Bearer <token>", in any letter case of the scheme.
func normalizedAuthorization(header string) (string, bool) {
	scheme, credentials, _ := strings.Cut(strings.TrimSpace(header), " ")
	credentials = strings.TrimSpace(credentials)
	if credentials == "" {
		return "", false
	}
	switch {
	case strings.EqualFold(scheme, "Basic"):
		return "Basic " + credentials, true
	case strings.EqualFold(scheme, "Bearer"):
		return "Bearer " + credentials, true
	}
	return "", false
}

func tigerGraphCaller(authorization string) (Caller, error) {
	userInfo, err := executeGSQLAs(tgHostname, authorization, "SHOW USER", tgGsPort)
	if err != nil {
		return Caller{}, err
	}
	name, roles := parseCaller(userInfo)
	return Caller{Name: name, Roles: roles}, nil
}

var userLine = regexp.MustCompile(`(?i)^([*-])?\s*-?\s*(?:Name|User Name|User)\s*:\s*(.+)$`)
var globalRolesLine = regexp.MustCompile(`(?i)^[*-]?\s*-?\s*(?:Global Roles|Roles)\s*:\s*(.+)$`)

// parseCaller returns the name and global roles of the user who ran SHOW
// USER. TigerGraph lists every user, with "*" before the caller, only for a
// superuser; any other user gets one block, their own, without the "*". The
// caller's block is therefore the "*" block, or else the only block.
func parseCaller(userInfo string) (string, []string) {
	type block struct {
		marked bool
		name   string
		roles  []string
	}
	var blocks []*block
	var current *block
	for _, line := range strings.Split(userInfo, "\n") {
		line = strings.TrimSpace(line)
		if m := userLine.FindStringSubmatch(line); m != nil {
			current = &block{marked: m[1] == "*", name: strings.TrimSpace(m[2])}
			blocks = append(blocks, current)
			continue
		}
		if current == nil {
			continue
		}
		if m := globalRolesLine.FindStringSubmatch(line); m != nil {
			for _, role := range strings.Split(m[1], ",") {
				if role = strings.TrimSpace(role); role != "" {
					current.roles = append(current.roles, role)
				}
			}
		}
	}
	var own []*block
	for _, b := range blocks {
		if b.marked {
			own = append(own, b)
		}
	}
	if len(own) == 0 {
		own = blocks
	}
	if len(own) != 1 {
		return "", nil
	}
	return own[0].name, own[0].roles
}
