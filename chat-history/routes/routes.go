package routes

import (
	"chat-history/db"
	"chat-history/structs"
	"encoding/base64"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net/http"
	"net/url"
	"slices"
	"strings"
	"time"
)

// Get all of the conversations for a user
// "GET /user/{userId}"
func GetUserConversations(w http.ResponseWriter, r *http.Request) {
	userId := r.PathValue("userId")
	caller, ok := verifyCaller(w, r)
	if !ok {
		return
	}
	if userId != caller.Name {
		writeReason(w, http.StatusForbidden,
			fmt.Sprintf("%s is not authorized to retrieve conversations for user %s", caller.Name, userId))
		return
	}

	conversations := db.GetUserConversations(userId)
	if out, err := json.MarshalIndent(conversations, "", "  "); err == nil {
		w.Header().Add("Content-Type", "application/json")
		w.Write([]byte(out))
	} else {
		panic(err)
	}
}

// Get the contents of a conversation (list of messages)
// "GET /conversation/{conversationId}?merge=bool"
func GetConversation(w http.ResponseWriter, r *http.Request) {
	conversationId := r.PathValue("conversationId")
	merge := strings.ToLower(r.URL.Query().Get("merge")) == "true"
	if caller, ok := verifyCaller(w, r); ok {
		conversation := db.GetUserConversationById(caller.Name, conversationId)
		if merge {
			conversation = mergeConversationHistory(conversation)
		}
		if out, err := json.MarshalIndent(conversation, "", "  "); err == nil {
			w.Header().Add("Content-Type", "application/json")
			w.Write([]byte(out))
		} else {
			panic(err)
		}
	}
}

// Returns a single branch of a conversation's history. The branch with the most recent message is always returned
func mergeConversationHistory(convo []structs.Message) []structs.Message {
	// TODO: report broken history (multiple nils) & cycle detection
	lookup := map[string]*structs.Message{} // store the parent of any given message, or nil if it's the first message
	var latest *structs.Message
	for _, m := range convo {
		lookup[m.MessageId.String()] = &m
		// if m is more recent than latest
		if latest == nil || latest.UpdatedAt.UnixMilli() < m.UpdatedAt.UnixMilli() {
			latest = &m
		}
	}

	// A message can name itself or a later message as its parent: each
	// message is taken once, so such a loop ends the branch.
	merged := []structs.Message{}
	seen := map[string]bool{}
	for latest != nil && !seen[latest.MessageId.String()] {
		seen[latest.MessageId.String()] = true
		merged = append(merged, *latest)
		if latest.ParentId == nil {
			break
		}
		latest = lookup[latest.ParentId.String()]
	}

	slices.SortFunc(merged, func(a, b structs.Message) int {
		if a.ID < b.ID {
			return -1
		} else if a.ID > b.ID {
			return 1
		}
		return 0
	})
	return merged
}

// Update the contents of a conversation (i.e., add a message, or update it's feedback)
// "POST /conversation"
func UpdateConversation(w http.ResponseWriter, r *http.Request) {
	// extract the body
	body, err := io.ReadAll(r.Body)
	if err != nil {
		panic(err)
	}
	message := structs.Message{}
	err = json.Unmarshal(body, &message)
	if err != nil {
		panic(err)
	}

	// check if the conversation trying to be written to belongs to the user
	if caller, ok := verifyCaller(w, r); ok {
		user := caller.Name
		userConvos := db.GetUserConversations(user)
		var conversation *structs.Conversation
		for _, c := range userConvos {
			if c.ConversationId == message.ConversationId {
				// write message to conversation
				conversation, err = db.UpdateConversationById(message)
				if err != nil {
					panic(err)
				}
				break
			}
		}

		// no convsersation with that ID was found
		if conversation == nil {
			// create a new convo and write message to it
			// TODO: use an LLM to get the Name
			name := ""
			conversation, err = db.NewConversation(user, name, message)
			if err != nil {
				panic(err)
			}
		}

		if out, err := json.MarshalIndent(conversation, "", "  "); err == nil {
			// return the conversation metadata
			w.Header().Add("Content-Type", "application/json")
			w.Write([]byte(out))
		} else {
			panic(err)
		}
	}
}

// Delete a conversation and its messages.
// "DELETE /conversation/{conversationId}"
func DeleteConversation(w http.ResponseWriter, r *http.Request) {
	conversationId := r.PathValue("conversationId")
	caller, ok := verifyCaller(w, r)
	if !ok {
		return
	}

	deleted, err := db.DeleteUserConversation(caller.Name, conversationId)
	if err != nil {
		panic(err)
	}
	w.Header().Add("Content-Type", "application/json")
	if !deleted {
		w.WriteHeader(http.StatusNotFound)
		w.Write([]byte(`{"reason":"conversation not found"}`))
		return
	}
	w.WriteHeader(http.StatusOK)
	w.Write([]byte(`{"message":"Conversation deleted successfully"}`))
}

// errUnauthorized: TigerGraph refused the sign-in.
var errUnauthorized = errors.New("TigerGraph refused the sign-in")

// executeGSQL sends a GSQL query to TigerGraph as username and password.
func executeGSQL(hostname, username, password, query, gsPort string) (string, error) {
	credentials := base64.StdEncoding.EncodeToString([]byte(username + ":" + password))
	return executeGSQLAs(hostname, "Basic "+credentials, query, gsPort)
}

// executeGSQLAs sends a GSQL query to TigerGraph with the given Authorization
// header (Basic or Bearer) and returns the response. TigerGraph 4 serves GSQL
// at /gsql/v1/statements; TigerGraph 3 at /gsqlserver/gsql/file.
func executeGSQLAs(hostname, authorization, query, gsPort string) (string, error) {
	base := fmt.Sprintf("%s:%s", hostname, gsPort)
	if strings.Contains(hostname, "tgcloud") {
		base = fmt.Sprintf("%s:443", hostname)
	}
	body, status, err := postGSQL(base+"/gsql/v1/statements", "text/plain", query, authorization)
	if err == nil && status == http.StatusNotFound {
		body, status, err = postGSQL(base+"/gsqlserver/gsql/file", "application/x-www-form-urlencoded",
			url.QueryEscape(query), authorization)
	}
	if err != nil {
		return "", err
	}
	if status == http.StatusUnauthorized || status == http.StatusForbidden {
		return "", errUnauthorized
	}
	if status != http.StatusOK {
		return "", fmt.Errorf("GSQL request failed with status %d", status)
	}
	return body, nil
}

func postGSQL(requestURL, contentType, data, authorization string) (string, int, error) {
	req, err := http.NewRequest("POST", requestURL, strings.NewReader(data))
	if err != nil {
		return "", 0, err
	}
	req.Header.Set("Content-Type", contentType)
	req.Header.Set("Authorization", authorization)
	resp, err := (&http.Client{Timeout: 30 * time.Second}).Do(req)
	if err != nil {
		return "", 0, err
	}
	defer resp.Body.Close()
	body, err := io.ReadAll(resp.Body)
	if err != nil {
		return "", resp.StatusCode, err
	}
	return string(body), resp.StatusCode, nil
}

// hasAdminAccess checks if the user's roles include any of the admin roles
func hasAdminAccess(userRoles []string, adminRoles []string) bool {
	for _, role := range userRoles {
		for _, adminRole := range adminRoles {
			if role == adminRole {
				return true
			}
		}
	}
	return false
}

// parseUserRoles extracts roles from the user information string
func parseUserRoles(userInfo string, userName string) []string {
	lines := strings.Split(userInfo, "\n")
	var roles []string
	var isUserSection bool

	for _, line := range lines {
		if strings.Contains(line, "Name:") {
			isUserSection = strings.Contains(line, userName)
		}
		if isUserSection && strings.Contains(line, "- Global Roles:") {
			parts := strings.Split(line, ":")
			if len(parts) > 1 {
				roles = append(roles, strings.Split(strings.TrimSpace(parts[1]), ", ")...)
			}
		}
	}

	return roles
}

// GetFeedback retrieves feedback data for conversations
// "Get /get_feedback"
func GetFeedback(conversationAccessRoles []string) http.HandlerFunc {
	return func(w http.ResponseWriter, r *http.Request) {
		caller, ok := verifyCaller(w, r)
		if !ok {
			return
		}
		usr := caller.Name
		if !hasAdminAccess(caller.Roles, conversationAccessRoles) {
			// Fetch chat history messages for this specific user
			conversations := db.GetUserConversations(usr)

			var allMessages []structs.Message

			for _, convo := range conversations {
				messages := db.GetUserConversationById(usr, convo.ConversationId.String())
				allMessages = append(allMessages, messages...)
			}
			// Marshal and write the response
			w.Header().Add("Content-Type", "application/json")
			w.WriteHeader(http.StatusOK)
			response, err := json.Marshal(allMessages)
			if err != nil {
				reason := []byte(`{"reason":"failed to marshal messages"}`)
				w.Header().Add("Content-Type", "application/json")
				w.WriteHeader(http.StatusInternalServerError)
				w.Write(reason)
				return
			}
			w.Write(response)
			return
		}

		// If the user has admin access, fetch all messages
		messages, err := db.GetAllMessages()
		if err != nil {
			reason := []byte(`{"reason":"failed to retrieve feedback data"}`)
			w.Header().Add("Content-Type", "application/json")
			w.WriteHeader(http.StatusInternalServerError)
			w.Write(reason)
			return
		}

		w.Header().Add("Content-Type", "application/json")
		w.WriteHeader(http.StatusOK)
		response, err := json.Marshal(messages)
		if err != nil {
			reason := []byte(`{"reason":"failed to marshal messages"}`)
			w.Header().Add("Content-Type", "application/json")
			w.WriteHeader(http.StatusInternalServerError)
			w.Write(reason)
			return
		}
		w.Write(response)
	}
}

// requireAdmin checks that the caller has one of the conversation access
// roles. It writes the error response and returns false otherwise.
func requireAdmin(w http.ResponseWriter, r *http.Request, adminRoles []string) bool {
	caller, ok := verifyCaller(w, r)
	if !ok {
		return false
	}
	if !hasAdminAccess(caller.Roles, adminRoles) {
		writeReason(w, http.StatusForbidden, "insufficient permissions")
		return false
	}
	return true
}

func writeReason(w http.ResponseWriter, code int, reason string) {
	body, _ := json.Marshal(map[string]string{"reason": reason})
	w.Header().Add("Content-Type", "application/json")
	w.WriteHeader(code)
	w.Write(body)
}

// ListMessages returns the stored text of messages, for the GraphRAG
// encryption job.
// "GET /messages?after=<id>&limit=<n>"
func ListMessages(adminRoles []string) http.HandlerFunc {
	return func(w http.ResponseWriter, r *http.Request) {
		if !requireAdmin(w, r, adminRoles) {
			return
		}
		var after uint64
		limit := 500
		if v := r.URL.Query().Get("after"); v != "" {
			if _, err := fmt.Sscan(v, &after); err != nil {
				writeReason(w, http.StatusBadRequest, "after must be a number")
				return
			}
		}
		if v := r.URL.Query().Get("limit"); v != "" {
			if _, err := fmt.Sscan(v, &limit); err != nil || limit < 1 || limit > 5000 {
				writeReason(w, http.StatusBadRequest, "limit must be 1 to 5000")
				return
			}
		}
		messages, err := db.ListMessageText(uint(after), limit)
		if err != nil {
			writeReason(w, http.StatusInternalServerError, "failed to read messages")
			return
		}
		body, _ := json.Marshal(messages)
		w.Header().Add("Content-Type", "application/json")
		w.Write(body)
	}
}

// SetMessages replaces the content and comment of messages.
// "POST /messages"
func SetMessages(adminRoles []string) http.HandlerFunc {
	return func(w http.ResponseWriter, r *http.Request) {
		if !requireAdmin(w, r, adminRoles) {
			return
		}
		var updates []db.MessageText
		if err := json.NewDecoder(r.Body).Decode(&updates); err != nil {
			writeReason(w, http.StatusBadRequest, "invalid body")
			return
		}
		if err := db.SetMessageText(updates); err != nil {
			writeReason(w, http.StatusInternalServerError, "failed to update messages")
			return
		}
		w.Header().Add("Content-Type", "application/json")
		w.Write([]byte(fmt.Sprintf(`{"updated":%d}`, len(updates))))
	}
}

// DeleteMessageList deletes messages by message id.
// "POST /messages/delete"
func DeleteMessageList(adminRoles []string) http.HandlerFunc {
	return func(w http.ResponseWriter, r *http.Request) {
		if !requireAdmin(w, r, adminRoles) {
			return
		}
		var body struct {
			MessageIds []string `json:"message_ids"`
		}
		if err := json.NewDecoder(r.Body).Decode(&body); err != nil {
			writeReason(w, http.StatusBadRequest, "invalid body")
			return
		}
		if err := db.DeleteMessages(body.MessageIds); err != nil {
			writeReason(w, http.StatusInternalServerError, "failed to delete messages")
			return
		}
		w.Header().Add("Content-Type", "application/json")
		w.Write([]byte(fmt.Sprintf(`{"deleted":%d}`, len(body.MessageIds))))
	}
}
