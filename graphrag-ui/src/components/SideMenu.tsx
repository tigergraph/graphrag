import { BsGrid } from "react-icons/bs";
import { IoDocumentTextOutline } from "react-icons/io5";
import { FiTerminal } from "react-icons/fi";
import { FiLoader } from "react-icons/fi";
import { IoCartOutline } from "react-icons/io5";
import { FiKey, FiTrash2 } from "react-icons/fi";
import { IoIosHelpCircleOutline } from "react-icons/io";
import { HiOutlineChatBubbleOvalLeft } from "react-icons/hi2";
import { MdKeyboardArrowDown, MdKeyboardArrowUp } from "react-icons/md";
import { IoIosArrowForward } from "react-icons/io";
import { useTheme } from "@/components/ThemeProvider";
import { safeJson } from "@/utils/safeJson";
import { GoGear } from "react-icons/go";
import { useState, useEffect, useRef } from "react";
import {
  Popover,
  PopoverContent,
  PopoverTrigger,
} from "@/components/ui/popover"
import { Button } from "@/components/ui/button"
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogClose,
  DialogHeader,
  DialogTitle,
  DialogTrigger,
} from "@/components/ui/dialog"
import { Input } from "@/components/ui/input"
import { Label } from "@/components/ui/label"
import {
  Table,
  TableBody,
  TableCaption,
  TableCell,
  TableFooter,
  TableHead,
  TableHeader,
  TableRow,
} from "@/components/ui/table"
import { IoPencil } from "react-icons/io5";
import {
  Select,
  SelectContent,
  SelectGroup,
  SelectItem,
  SelectLabel,
  SelectTrigger,
  SelectValue,
} from "@/components/ui/select"
import { RadioGroup, RadioGroupItem } from "@/components/ui/radio-group"
import { FaPaperclip } from "react-icons/fa6";
import { useCallback } from "react";
import { conversationManager } from "../actions/ActionProvider";
import { useConfirm } from "@/hooks/useConfirm";
import { useAlert } from "@/hooks/useAlert";
import { useNavigate } from "react-router-dom";

// TODO make dynamic
const WS_HISTORY_URL = "/ui/user";
const WS_CONVO_URL = "/ui/conversation";
// How many conversations to load at a time. Only the visible ones have their
// messages fetched, so a long history can't flood the browser with requests.
const PAGE_SIZE = 10;

const SideMenu = ({
  height,
  setGetConversationId,
  width,
}: {
  height?: string;
  setGetConversationId?: any;
  width?: number;
}) => {
  const getTheme = useTheme().theme;
  // const [conhistory, setConHistory] = useState([]);
  const [conversationId, setConversationId] = useState<any[]>([]);
  const [conversationId2, setConversationId2] = useState<any[]>([]);
  const [newSet, setNewSet] = useState<any[]>([]);
  const [expandedConversations, setExpandedConversations] = useState<Set<string>>(new Set());
  const [activeConversationId, setActiveConversationId] = useState<string | null>(null);
  // Full sorted conversation list (ids + timestamps only, no messages) and how
  // many of them have had their messages loaded so far.
  const [convList, setConvList] = useState<any[]>([]);
  const [loadedCount, setLoadedCount] = useState(0);
  const [loadingMore, setLoadingMore] = useState(false);
  const [clearing, setClearing] = useState(false);
  const [clearingAll, setClearingAll] = useState(false);
  // Multi-select: pick several shown conversations and delete them together.
  const [selecting, setSelecting] = useState(false);
  const [selected, setSelected] = useState<Set<string>>(new Set());
  const [deletingSelected, setDeletingSelected] = useState(false);
  const [deletingOne, setDeletingOne] = useState(false);
  // Any delete in flight: keeps the other delete actions disabled meanwhile.
  const busy = clearing || deletingOne;
  // The list as last rendered, read when a delete lands: a background refresh
  // may have replaced it since the delete was started.
  const convListRef = useRef<any[]>([]);
  convListRef.current = convList;
  const [confirm, confirmDialog] = useConfirm();
  const [alert, alertDialog] = useAlert();
  // Fade + disable the side menu (conversation list + New Chat) while
  // the chat is streaming an answer, so the user can't unmount Chat by
  // switching conversations mid-response.
  const [chatStreaming, setChatStreaming] = useState(false);
  useEffect(() => {
    const onStart = () => setChatStreaming(true);
    const onEnd = () => setChatStreaming(false);
    window.addEventListener("chat:streaming-start", onStart);
    window.addEventListener("chat:streaming-end", onEnd);
    return () => {
      window.removeEventListener("chat:streaming-start", onStart);
      window.removeEventListener("chat:streaming-end", onEnd);
    };
  }, []);
  const navigate = useNavigate();


  function formatDate(dateString: any) {
    const options = { year: "numeric" as const, month: "long" as const, day: "numeric" as const}
    return new Date(dateString).toLocaleDateString(undefined, options)
  }

  const DETAIL_CONCURRENCY = 2;

  const fetchWithRetry = useCallback(async (url: string, settings: RequestInit) => {
    const maxAttempts = 4;
    for (let attempt = 0; attempt < maxAttempts; attempt++) {
      const response = await fetch(url, settings);
      if (response.status !== 503 || attempt === maxAttempts - 1) {
        return response;
      }
      const retryAfter = Number(response.headers.get("Retry-After"));
      const delayMs = Number.isFinite(retryAfter) && retryAfter > 0
        ? Math.min(retryAfter * 1000, 3000)
        : 250 * (attempt + 1);
      await new Promise((resolve) => setTimeout(resolve, delayMs));
    }
    return fetch(url, settings);
  }, []);

  // Fetch the conversation LIST only (ids + timestamps); cheap, one request.
  const fetchConvList = useCallback(async () => {
    const creds = sessionStorage.getItem("auth");
    const username = sessionStorage.getItem("username");
    if (!username || !creds) return [];
    const settings = {
      method: "GET",
      headers: { Authorization: creds, "Content-Type": "application/json" },
    };
    const response = await fetchWithRetry(`${WS_HISTORY_URL}/${username}`, settings);
    if (!response.ok) return [];
    const data = await safeJson(response);
    if (!Array.isArray(data) || data.length === 0) return [];
    // Most recently updated first (falls back to create_ts).
    return [...data].sort((a: any, b: any) => {
      const timeA = new Date(a.update_ts || a.create_ts).getTime();
      const timeB = new Date(b.update_ts || b.create_ts).getTime();
      return timeB - timeA;
    });
  }, [fetchWithRetry]);

  // Load message content for a small batch of list items (the only place that
  // hits /ui/conversation/<id>) with bounded concurrency so it cooperates with
  // the backend history admission limit.
  const loadDetails = useCallback(async (items: any[]) => {
    const creds = sessionStorage.getItem("auth");
    const settings = {
      method: "GET",
      headers: { Authorization: creds!, "Content-Type": "application/json" },
    };
    const results: any[] = new Array(items.length).fill(null);
    let nextIndex = 0;
    const workers = Array.from(
      { length: Math.min(DETAIL_CONCURRENCY, items.length) },
      async () => {
        while (nextIndex < items.length) {
          const idx = nextIndex++;
          const item = items[idx];
          try {
            const r = await fetchWithRetry(`${WS_CONVO_URL}/${item.conversation_id}`, settings);
            if (!r.ok) continue;
            const content = await safeJson(r);
            let lastUpdateTime = item.update_ts || item.create_ts;
            if (Array.isArray(content) && content.length > 0) {
              const times = content
                .map((m: any) => m.create_ts || m.update_ts)
                .filter((t: any) => t != null)
                .map((t: any) => new Date(t).getTime());
              if (times.length > 0) lastUpdateTime = new Date(Math.max(...times)).toISOString();
            }
            results[idx] = {
              conversation_id: item.conversation_id,
              content,
              date: formatDate(item.create_ts),
              create_ts: item.create_ts,
              update_ts: lastUpdateTime,
            };
          } catch (error) {
            // Leave entry null on transient failure.
          }
        }
      }
    );
    await Promise.all(workers);
    return results.filter((c) => c !== null);
  }, [fetchWithRetry]);

  // Initial / refresh load: latest PAGE_SIZE conversations only.
  const fetchHistory2 = useCallback(async () => {
    try {
      const list = await fetchConvList();
      const firstBatch = list.slice(0, PAGE_SIZE);
      const details = await loadDetails(firstBatch);
      setConvList(list);
      setConversationId(details as any);
      setLoadedCount(firstBatch.length);
    } catch (error) {
      setConversationId([]);
      setConvList([]);
      setLoadedCount(0);
    }
  }, [fetchConvList, loadDetails]);

  // "more…": load the next PAGE_SIZE conversations' messages and append.
  const loadMore = useCallback(async () => {
    if (loadingMore) return;
    setLoadingMore(true);
    try {
      const nextBatch = convList.slice(loadedCount, loadedCount + PAGE_SIZE);
      const details = await loadDetails(nextBatch);
      setConversationId((prev: any[]) => [...prev, ...(details as any[])]);
      setLoadedCount((c) => c + nextBatch.length);
    } finally {
      setLoadingMore(false);
    }
  }, [convList, loadedCount, loadingMore, loadDetails]);

  // Delete the older (not-yet-loaded) conversations. Done in small concurrent
  // batches so clearing a long history can't itself flood the browser.
  const clearOlder = useCallback(async () => {
    const n = convList.length - loadedCount;
    if (n <= 0) return;
    const ok = await confirm(
      `Delete ${n} older conversation${n === 1 ? "" : "s"}?\n\n` +
        `This permanently removes them and cannot be undone.`
    );
    if (!ok) return;
    setClearing(true);
    try {
      const creds = sessionStorage.getItem("auth");
      const settings = {
        method: "DELETE",
        headers: { Authorization: creds!, "Content-Type": "application/json" },
      };
      const older = convList.slice(loadedCount);
      const BATCH = 5;
      for (let i = 0; i < older.length; i += BATCH) {
        const chunk = older.slice(i, i + BATCH);
        await Promise.all(
          chunk.map((c: any) =>
            fetch(`${WS_CONVO_URL}/${c.conversation_id}`, settings).catch(() => {})
          )
        );
      }
      setConvList((prev: any[]) => prev.slice(0, loadedCount));
    } finally {
      setClearing(false);
    }
  }, [convList, loadedCount, confirm]);

  const handleNewChat = () => {
    conversationManager.startNewConversation();
    // Clear any selected conversation data
    sessionStorage.removeItem('selectedConversationData');
    // Force navigation by reloading if already on chat page
    if (window.location.pathname === "/chat") {
      window.location.reload();
    } else {
      navigate("/chat");
    }
  };

  // Delete conversations by id, a few at a time so a long history can't flood
  // the browser. Returns the ids the server confirmed deleted.
  const deleteConversations = async (ids: string[]) => {
    const creds = sessionStorage.getItem("auth");
    const settings = {
      method: "DELETE",
      headers: { Authorization: creds!, "Content-Type": "application/json" },
    };
    const deleted = new Set<string>();
    const BATCH = 5;
    for (let i = 0; i < ids.length; i += BATCH) {
      const results = await Promise.all(
        ids.slice(i, i + BATCH).map((id) =>
          fetch(`${WS_CONVO_URL}/${id}`, settings)
            .then((r) => (r.ok ? id : null))
            .catch(() => null)
        )
      );
      results.forEach((id) => { if (id) deleted.add(id); });
    }
    return deleted;
  };

  // Drop deleted conversations from the sidebar. If the open conversation was
  // one of them, start a new chat rather than keep showing it.
  const forgetConversations = (deleted: Set<string>) => {
    if (deleted.size === 0) return;
    setConvList((prev: any[]) => prev.filter((c: any) => !deleted.has(c.conversation_id)));
    setConversationId((prev: any[]) => prev.filter((c: any) => !deleted.has(c.conversation_id)));
    setLoadedCount((c) => {
      const gone = convListRef.current
        .slice(0, c)
        .filter((x: any) => deleted.has(x.conversation_id)).length;
      return Math.max(0, c - gone);
    });
    const openId = conversationManager.getCurrentConversationId();
    if ((openId && deleted.has(openId)) || (activeConversationId && deleted.has(activeConversationId))) {
      handleNewChat();
    }
  };

  const deleteOne = async (id: string) => {
    const ok = await confirm(
      "Delete this conversation?\n\nThis permanently removes it and cannot be undone."
    );
    if (!ok) return;
    setDeletingOne(true);
    let deleted: Set<string>;
    try {
      deleted = await deleteConversations([id]);
      forgetConversations(deleted);
    } finally {
      setDeletingOne(false);
    }
    if (deleted.size === 0) {
      await alert("The conversation could not be deleted. Please try again.");
    }
  };

  const clearAll = async () => {
    const n = convList.length;
    if (n === 0) return;
    const ok = await confirm(
      `Delete all ${n} conversation${n === 1 ? "" : "s"}?\n\n` +
        `This permanently removes them and cannot be undone.`
    );
    if (!ok) return;
    setClearing(true);
    setClearingAll(true);
    let failed = 0;
    try {
      const deleted = await deleteConversations(convList.map((c: any) => c.conversation_id));
      forgetConversations(deleted);
      failed = n - deleted.size;
    } finally {
      setClearing(false);
      setClearingAll(false);
    }
    if (failed > 0) {
      await alert(
        `${failed} of ${n} conversation${n === 1 ? "" : "s"} could not be deleted. Please try again.`
      );
    }
  };

  const visibleIds: string[] = newSet.map((c: any) => c.conversation_id);
  // Only conversations still shown count as selected, so a refresh that drops
  // one can't leave it selected out of sight.
  const selectedIds = visibleIds.filter((id) => selected.has(id));
  const allSelected = visibleIds.length > 0 && selectedIds.length === visibleIds.length;

  const exitSelecting = () => {
    setSelecting(false);
    setSelected(new Set());
  };

  const toggleSelected = (id: string) => {
    setSelected((prev) => {
      const next = new Set(prev);
      if (next.has(id)) next.delete(id);
      else next.add(id);
      return next;
    });
  };

  const toggleSelectAll = () => {
    setSelected(allSelected ? new Set() : new Set(visibleIds));
  };

  const deleteSelected = async () => {
    const ids = selectedIds;
    const n = ids.length;
    if (n === 0) return;
    const ok = await confirm(
      `Delete ${n} selected conversation${n === 1 ? "" : "s"}?\n\n` +
        `This permanently removes them and cannot be undone.`
    );
    if (!ok) return;
    setClearing(true);
    setDeletingSelected(true);
    let failed = 0;
    try {
      const deleted = await deleteConversations(ids);
      forgetConversations(deleted);
      failed = n - deleted.size;
      // Keep only the ones that failed selected, so they can be retried.
      setSelected(new Set(ids.filter((id) => !deleted.has(id))));
      if (failed === 0) setSelecting(false);
    } finally {
      setClearing(false);
      setDeletingSelected(false);
    }
    if (failed > 0) {
      await alert(
        `${failed} of ${n} conversation${n === 1 ? "" : "s"} could not be deleted. Please try again.`
      );
    }
  };

  // eslint-disable-next-line
  // @ts-ignore
  const resumeConvo = async (id):any => {
    try {
      // Load conversation into conversation manager
      conversationManager.loadConversation(id);

      // Set as active conversation and expand it
      setActiveConversationId(id);
      setExpandedConversations(prev => new Set([...prev, id]));

      // Store conversation data for the chat component
      const creds = sessionStorage.getItem("auth");
      if (!creds) {
        return;
      }

      const settings = {
        method: 'GET',
        headers: {
          Authorization: creds!,
          "Content-Type": "application/json",
        }
      }

      const response = await fetch(`${WS_CONVO_URL}/${id}`, settings);
      if (!response.ok) {
        return;
      }

      const data = await safeJson(response);
      setConversationId2(data);

      // Store the conversation data in sessionStorage for the chat component
      sessionStorage.setItem('selectedConversationData', JSON.stringify(data));

      // Force reload to restart the WebSocket connection with the conversation ID
      // This ensures the Bot component re-initializes and loads the conversation messages
      if (window.location.pathname === "/chat") {
        window.location.reload();
      } else {
        navigate("/chat");
      }
    } catch (error) {
      // Silently handle error
    }
  }

  const toggleConversation = (conversationId: string) => {
    setExpandedConversations(prev => {
      const newSet = new Set(prev);
      if (newSet.has(conversationId)) {
        newSet.delete(conversationId);
      } else {
        newSet.add(conversationId);
      }
      return newSet;
    });
  }

  const renderConvoHistory = () => {
    // Only truly empty history gets the empty state; if every loaded
    // conversation was deleted but older ones remain, keep the footer so
    // "more…" and "Clear all" stay reachable.
    if (newSet.length === 0 && convList.length === 0) {
      return (
        <div className="mb-[200px] px-6 pt-4">
          <p className="text-sm text-gray-500 dark:text-gray-400">
            No chat history yet. Start a new conversation to see it here.
          </p>
        </div>
      );
    }

    // Group conversations by date
    const groupedByDate = newSet.reduce((acc: Record<string, any[]>, item: any) => {
      const date = item.date;
      if (!acc[date]) {
        acc[date] = [];
      }
      acc[date].push(item);
      return acc;
    }, {} as Record<string, any[]>);

    // Sort dates (most recently updated first) - convert to array and sort by the first conversation's timestamp
    const sortedDates = Object.entries(groupedByDate).sort(([, convsA], [, convsB]) => {
      const timeA = new Date(convsA[0]?.update_ts || convsA[0]?.create_ts || convsA[0]?.date || 0).getTime();
      const timeB = new Date(convsB[0]?.update_ts || convsB[0]?.create_ts || convsB[0]?.date || 0).getTime();
      return timeB - timeA; // Most recently updated first
    });

    return (
      <div className="mb-[200px]">
        {selecting && (
          <label className="flex items-center gap-3 px-9 pt-4 text-sm text-black dark:text-white cursor-pointer select-none">
            <input
              type="checkbox"
              className="h-4 w-4 cursor-pointer"
              checked={allSelected}
              ref={(el) => {
                if (el) el.indeterminate = selectedIds.length > 0 && !allSelected;
              }}
              onChange={toggleSelectAll}
              aria-label="Select all conversations"
            />
            <span>
              {selectedIds.length > 0 ? `${selectedIds.length} selected` : "Select all"}
            </span>
          </label>
        )}
        {sortedDates.map(([date, conversations]) => {
          return (
            <div key={date}>
              <h4 className="Urbane-Medium text-lg pl-6 pt-5 text-black dark:text-white">
                {date}
              </h4>
              <ul className="menu border-b border-gray-300 dark:border-[#3D3D3D] text-black mx-6">
                {conversations.map((item: any, idx: number) => {
                  const isExpanded = expandedConversations.has(item.conversation_id);
                  const isActive = activeConversationId === item.conversation_id;

                  // Get all user messages for display
                  const userMessages = item.content?.filter((msg: any) => msg.role === "user") || [];
                  const firstUserMessage = userMessages[0];
                  const previewText = firstUserMessage?.content || "No messages";

                  return (
                    <li key={`${item.conversation_id}-${idx}`} className="text-ellipsis">
                      <div className={`${isActive ? 'bg-gray-100 dark:bg-gray-800' : ''} rounded`}>
                        <a 
                          href="#" 
                          className={`group flex py-3 my-3 px-3 items-center hover:bg-gray-100 dark:hover:bg-gray-800 rounded cursor-pointer ${isActive ? 'font-medium' : ''}`}
                          onClick={(e) => {
                            e.preventDefault();
                            if (selecting) toggleSelected(item.conversation_id);
                            else resumeConvo(item.conversation_id);
                          }}
                        >
                          {selecting && (
                            <input
                              type="checkbox"
                              className="h-4 w-4 mr-3 flex-shrink-0 cursor-pointer"
                              checked={selected.has(item.conversation_id)}
                              readOnly
                              tabIndex={-1}
                              aria-label="Select conversation"
                            />
                          )}
                          <HiOutlineChatBubbleOvalLeft className="text-xl mr-3 flex-shrink-0" />
                          <div className="truncate flex-1">{previewText}</div>
                          {userMessages.length > 1 && (
                            <button
                              onClick={(e) => {
                                e.preventDefault();
                                e.stopPropagation();
                                toggleConversation(item.conversation_id);
                              }}
                              className="ml-2 flex-shrink-0 p-1 hover:bg-gray-200 dark:hover:bg-gray-700 rounded"
                            >
                              {isExpanded ? (
                                <MdKeyboardArrowUp className="text-xl" />
                              ) : (
                                <MdKeyboardArrowDown className="text-xl" />
                              )}
                            </button>
                          )}
                          {!selecting && (
                          <button
                            onClick={(e) => {
                              e.preventDefault();
                              e.stopPropagation();
                              deleteOne(item.conversation_id);
                            }}
                            disabled={busy || loadingMore}
                            aria-label="Delete conversation"
                            title="Delete conversation"
                            className="ml-1 flex-shrink-0 p-1 rounded text-gray-400 opacity-40 group-hover:opacity-100 focus:opacity-100 hover:text-red-600 hover:bg-gray-200 dark:hover:bg-gray-700 dark:hover:text-red-400 disabled:opacity-50"
                          >
                            <FiTrash2 className="text-base" />
                          </button>
                          )}
                        </a>
                        {isExpanded && userMessages.length > 1 && (
                          <div className="px-3 pb-3 ml-8 border-l-2 border-gray-300 dark:border-gray-600">
                            {userMessages.slice(1).map((msg: any, msgIdx: number) => (
                              <div
                                key={msgIdx}
                                className="py-2 text-sm text-gray-600 dark:text-gray-400 truncate cursor-pointer hover:text-gray-900 dark:hover:text-gray-200"
                                onClick={(e) => {
                                  e.preventDefault();
                                  if (selecting) toggleSelected(item.conversation_id);
                                  else resumeConvo(item.conversation_id);
                                }}
                              >
                                {msg.content}
                              </div>
                            ))}
                          </div>
                        )}
                      </div>
                    </li>
                  );
                })}
              </ul>
            </div>
          );
        })}
        {convList.length > 0 && (
          <div className="px-6 py-4 flex items-center justify-between gap-3">
            {loadedCount < convList.length ? (
              <button
                onClick={loadMore}
                disabled={loadingMore || busy}
                className="text-sm text-gray-500 hover:text-gray-900 dark:text-gray-400 dark:hover:text-gray-200 disabled:opacity-50"
              >
                {loadingMore ? "Loading…" : `more… (${convList.length - loadedCount} older)`}
              </button>
            ) : (
              <span />
            )}
            {selecting ? (
            <div className="flex items-center gap-3">
              <button
                onClick={exitSelecting}
                disabled={deletingSelected}
                className="text-sm text-gray-500 hover:text-gray-900 dark:text-gray-400 dark:hover:text-gray-200 disabled:opacity-50"
              >
                Cancel
              </button>
              <button
                onClick={deleteSelected}
                disabled={selectedIds.length === 0 || busy || loadingMore}
                className="text-sm text-red-600 hover:text-red-700 dark:text-red-400 dark:hover:text-red-300 disabled:opacity-50"
              >
                {deletingSelected ? "Deleting…" : `Delete selected (${selectedIds.length})`}
              </button>
            </div>
            ) : (
            <div className="flex items-center gap-3">
              <button
                onClick={() => setSelecting(true)}
                disabled={busy || loadingMore || visibleIds.length === 0}
                className="text-sm text-gray-500 hover:text-gray-900 dark:text-gray-400 dark:hover:text-gray-200 disabled:opacity-50"
              >
                Select
              </button>
              {loadedCount < convList.length && (
                <button
                  onClick={clearOlder}
                  disabled={busy}
                  className="text-sm text-gray-400 hover:text-red-600 dark:text-gray-500 dark:hover:text-red-400 disabled:opacity-50"
                >
                  {clearing && !clearingAll ? "Clearing…" : "Clear older"}
                </button>
              )}
              <button
                onClick={clearAll}
                disabled={busy || loadingMore}
                className="text-sm text-gray-400 hover:text-red-600 dark:text-gray-500 dark:hover:text-red-400 disabled:opacity-50"
              >
                {clearingAll ? "Clearing…" : "Clear all"}
              </button>
            </div>
            )}
          </div>
        )}
      </div>
    )
  }


  useEffect(() => {
    fetchHistory2();
  }, [fetchHistory2]);

  // Refresh history when component becomes visible (user returns to chat page)
  useEffect(() => {
    const handleVisibilityChange = () => {
      if (!document.hidden) {
        fetchHistory2();
      }
    };

    document.addEventListener('visibilitychange', handleVisibilityChange);
    return () => document.removeEventListener('visibilitychange', handleVisibilityChange);
  }, [fetchHistory2]);

  // Listen for conversation creation/update events to refresh the history
  useEffect(() => {
    const handleConversationEvent = () => {
      // Debounce to avoid too many refreshes
      setTimeout(() => {
        fetchHistory2();
      }, 500);
    };

    window.addEventListener('conversationCreated', handleConversationEvent);
    window.addEventListener('conversationUpdated', handleConversationEvent);

    return () => {
      window.removeEventListener('conversationCreated', handleConversationEvent);
      window.removeEventListener('conversationUpdated', handleConversationEvent);
    };
  }, [fetchHistory2]);

  useEffect(() => {
    setGetConversationId(conversationId);
    // Sort by update_ts (most recently updated first), fallback to create_ts
    const sorted = [...conversationId].sort((a, b) => {
      const timeA = new Date(a.update_ts || a.create_ts || a.date).getTime();
      const timeB = new Date(b.update_ts || b.create_ts || b.date).getTime();
      return timeB - timeA; // Most recently updated first
    });
    setNewSet(sorted);
  }, [conversationId])

  // Track active conversation from conversationManager
  useEffect(() => {
    const checkActiveConversation = () => {
      const currentId = conversationManager.getCurrentConversationId();
      if (currentId && currentId !== activeConversationId) {
        setActiveConversationId(currentId);
        // Auto-expand the active conversation
        setExpandedConversations(prev => new Set([...prev, currentId]));
      } else if (!currentId) {
        setActiveConversationId(null);
      }
    };

    // Check immediately
    checkActiveConversation();

    // Check periodically (every 500ms) to catch changes
    const interval = setInterval(checkActiveConversation, 500);

    return () => clearInterval(interval);
  }, [activeConversationId]);

  return (
    <div
      className={`hidden md:block overflow-y-auto ${height ? "" : "h-[100vh]"} ${chatStreaming ? "pointer-events-none opacity-50" : ""}`}
      style={{ width: width ?? 320, minWidth: width ?? 320 }}
      aria-disabled={chatStreaming}
      title={chatStreaming ? "Disabled while the chat is generating an answer" : undefined}
    >
      <div className="border-b border-gray-300 dark:border-[#3D3D3D] h-[70px]">
        <div className="flex items-center">
          <img
            src={
              getTheme === "dark" || getTheme === "system"
                ? "./tg-logo-bk2.svg"
                : "./tg-logo.svg"
            }
            className="min-h-[32px] pt-5 pl-5 min-w-[144px]'"
          />
          {/* <Popover>
            <PopoverTrigger className="ml-auto"><GoGear className="text-lg mr-5 mt-4"/></PopoverTrigger>
            <PopoverContent className="flex flex-col">





            <Dialog>
              <DialogTrigger asChild>
                <Button variant="outline">Create Knowledge Graph</Button>
              </DialogTrigger>
              <DialogContent className="sm:max-w-[425px]">
                <DialogHeader>
                  <DialogTitle>Create Knowledge Graph</DialogTitle>
                </DialogHeader>
                <div className="grid gap-4 py-4">
                  <div className="grid grid-cols-4 items-center gap-4">
                    <Input
                      id="filename"
                      defaultValue="Paste a filename or url"
                      className="col-span-4"
                    />
                  </div>
                  <div className="flex mt-5"><FaPaperclip className="mr-2" /> <span>Attach file (html, pdf, txt)</span></div>
                </div>
                <DialogFooter>
                  <Button type="submit">Create</Button>
                </DialogFooter>
              </DialogContent>
            </Dialog>









            <Dialog>
              <DialogTrigger asChild>
                <Button variant="outline">Describe Graph Queries</Button>
              </DialogTrigger>
              <DialogContent className="sm:max-w-[900px]">
                <DialogHeader>
                  <DialogTitle>Describe Graph Queries</DialogTitle>
                </DialogHeader>






                <Table>
                  <TableHeader>
                    <TableRow>
                      <TableHead className="w-[100px]">Query Name</TableHead>
                      <TableHead>Description</TableHead>
                    </TableRow>
                  </TableHeader>
                  <TableBody>
                    <TableRow>
                      <TableCell className="font-medium">find_transactions_unusual_for_merchant</TableCell>
                      <TableCell>This query reports transactions having...</TableCell>
                    </TableRow>
                    <TableRow>
                      <TableCell className="font-medium">find_transactions_unusual_for_card</TableCell>
                      <TableCell>This query reports transactions having...</TableCell>
                    </TableRow>
                    <TableRow>
                      <TableCell className="font-medium">find_transactions_unusual_velocity</TableCell>
                      <TableCell>[no description yet]</TableCell>
                    </TableRow>
                    <TableRow>
                      <TableCell className="font-medium">find_transactions_unusual_velocity</TableCell>
                      <TableCell>[no description yet]</TableCell>
                    </TableRow>
                  </TableBody>
                </Table>



                <DialogFooter>
                  <Button type="submit">Save</Button>
                </DialogFooter>
              </DialogContent>
            </Dialog>








          <Dialog>
            <DialogTrigger asChild>
              <Button variant="outline">Select LLM</Button>
            </DialogTrigger>
            <DialogContent className="sm:max-w-[425px]">
              <DialogHeader>
                <DialogTitle>Select LLM</DialogTitle>
                <DialogDescription>
                  Please choose your AI provider and its Large Language Model. It may affect results you get.  
                </DialogDescription>
              </DialogHeader>

              <Select>
                <SelectTrigger className="w-[180px]">
                  <SelectValue placeholder="Select" />
                </SelectTrigger>
                <SelectContent>
                  <SelectGroup>
                    <SelectLabel>TBD</SelectLabel>
                  </SelectGroup>
                </SelectContent>
              </Select>

              <RadioGroup defaultValue="comfortable">
                <div className="flex items-center space-x-2">
                  <RadioGroupItem value="default" id="r1" />
                  <Label htmlFor="r1">ChatGPT-4o</Label>
                </div>
                <div className="flex items-center space-x-2">
                  <RadioGroupItem value="comfortable" id="r2" />
                  <Label htmlFor="r2">ChatGPT-4</Label>
                </div>
                <div className="flex items-center space-x-2">
                  <RadioGroupItem value="compact" id="r3" />
                  <Label htmlFor="r3">ChatGPT-3.5</Label>
                </div>
              </RadioGroup>


              <DialogFooter>
                <Button type="submit">Save</Button>
              </DialogFooter>
            </DialogContent>
          </Dialog>





            </PopoverContent>
          </Popover>  */}

        </div>
      </div>

      <div 
        className="gradient rounded-lg h-[44px] flex items-center justify-center mx-5 mt-5 text-white cursor-pointer"
        onClick={() => handleNewChat()}
      >
        + New Chat
      </div>

      <h1 className="Urbane-Medium text-lg pl-4 pt-5 text-black dark:text-white flex">
        <img src="./tg-logo-bk.svg" className="mr-3 ml-2" />
        <span>Chat history</span>
      </h1>

      {renderConvoHistory()}

      {confirmDialog}
      {alertDialog}

      {/* <div
        className={`hidden md:block w-[320px] md:max-w-[320px] absolute bg-white dark:bg-background dark:border-[#3D3D3D] rounded-bl-3xl border-t ${height ? "open-dialog-avatar" : "bottom-0"}`}
      >
        <div className="flex justify-center items-center text-sm h-[80px]">
          <div>
            <img src="./avatar.svg" className="h-[42px] w-[42px] mr-4" />
          </div>
          <div className="mr-4">
            Charles P.
            <br />
            Charles.1980@gmail.com
          </div>
          <IoIosArrowForward />
        </div>
      </div> */}
    </div>
  );
};

export default SideMenu;
