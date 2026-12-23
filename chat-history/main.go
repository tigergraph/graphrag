package main

import (
	"chat-history/config"
	"chat-history/db"
	"chat-history/middleware"
	"chat-history/routes"
	"fmt"
	"net/http"
	"os"
	"strings"
	"time"
)

func main() {
	configPath := os.Getenv("CONFIG_FILES")

	cfg, err := config.LoadConfig(map[string]string{
		"tgconfig":   configPath,
	})
	if err != nil {
		panic(err)
	}
	db.InitDB(cfg.ChatDbConfig.DbPath, cfg.ChatDbConfig.DbLogPath)

	// Every request is checked with TigerGraph, as the user who sent it.
	authCache := 60 * time.Second
	if s := cfg.ChatDbConfig.AuthCacheSeconds; s != nil {
		authCache = time.Duration(*s) * time.Second
	}
	routes.Configure(cfg.TgDbConfig.Hostname, cfg.TgDbConfig.GsPort, authCache)

	// make router
	router := http.NewServeMux()

	// Health check endpoint
	router.HandleFunc("GET /", func(w http.ResponseWriter, r *http.Request) {
		w.Write([]byte(`{"status":"OK"}`))
	})

	router.HandleFunc("GET /user/{userId}", routes.GetUserConversations)
	router.HandleFunc("GET /conversation/{conversationId}", routes.GetConversation)
	router.HandleFunc("DELETE /conversation/{conversationId}", routes.DeleteConversation)
	router.HandleFunc("POST /conversation", routes.UpdateConversation)
	router.HandleFunc("GET /get_feedback", routes.GetFeedback(cfg.ChatDbConfig.ConversationAccessRoles))
	// Admin endpoints for the GraphRAG encryption job.
	router.HandleFunc("GET /messages", routes.ListMessages(cfg.ChatDbConfig.ConversationAccessRoles))
	router.HandleFunc("POST /messages", routes.SetMessages(cfg.ChatDbConfig.ConversationAccessRoles))
	router.HandleFunc("POST /messages/delete", routes.DeleteMessageList(cfg.ChatDbConfig.ConversationAccessRoles))

	// create server with middleware
	dev := strings.ToLower(os.Getenv("DEV")) == "true"
	var port string
	if dev {
		port = fmt.Sprintf("localhost:%s", cfg.ChatDbConfig.Port)
	} else {
		port = fmt.Sprintf(":%s", cfg.ChatDbConfig.Port)
	}

	handler := middleware.ChainMiddleware(router,
		middleware.Logger(), // recoverer already included from RequestLogger by default
	)
	s := http.Server{Addr: port, Handler: handler}

	fmt.Printf("Server running on port %s\n", port)
	s.ListenAndServe()
}
