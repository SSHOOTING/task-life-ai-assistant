(() => {
  "use strict";

  const localToday = () => new Date().toLocaleDateString("sv-SE");
  const clock = () =>
    new Date().toLocaleTimeString("zh-CN", {
      hour: "2-digit",
      minute: "2-digit",
      hour12: false
    });
  let backendConnected = false;

  function markBackendState(taskCount = null) {
    if (!backendConnected) return;
    const side = document.querySelector(".side-foot");
    if (side) {
      side.innerHTML = "本地后端已连接<br>待办为真实事项，其他栏目仍为原型数据";
    }
    document.querySelectorAll(".pagehead p").forEach((node) => {
      if (node.textContent.includes("示例数据")) {
        node.textContent =
          taskCount === 0
            ? "小日子 · 已连接本地后端 · 今日暂无事项"
            : "小日子 · 已连接本地后端";
      }
    });
  }

  function status(text, tone = "ok") {
    let node = document.getElementById("backend-bridge-status");
    if (!node) {
      node = document.createElement("div");
      node.id = "backend-bridge-status";
      Object.assign(node.style, {
        position: "fixed",
        top: "12px",
        right: "12px",
        zIndex: "20",
        maxWidth: "min(92vw, 420px)",
        padding: "8px 12px",
        borderRadius: "12px",
        fontSize: "13px",
        lineHeight: "1.45",
        boxShadow: "0 4px 18px #493c2015",
        pointerEvents: "none"
      });
      document.body.appendChild(node);
    }
    node.textContent = text;
    node.style.background = tone === "error" ? "#fff1ed" : "#e6eee3";
    node.style.color = tone === "error" ? "#884b37" : "#365745";
    window.setTimeout(() => {
      if (node.textContent === text) node.remove();
    }, 5000);
  }

  async function requestJson(url, options = {}) {
    const response = await fetch(url, {
      credentials: "same-origin",
      ...options
    });
    let body;
    try {
      body = await response.json();
    } catch {
      body = { message: `HTTP ${response.status}` };
    }
    if (!response.ok) {
      throw new Error(body.message || body.code || `HTTP ${response.status}`);
    }
    return body;
  }

  function apiTaskToUi(task) {
    const done = task.status === "done";
    const date = task.occurred_on || localToday();
    const due = task.due_at ? new Date(task.due_at) : null;
    return {
      id: `api-${task.record_id}`,
      apiRecordId: task.record_id,
      title: task.title || task.content || "未命名事项",
      date,
      time: due && !Number.isNaN(due.getTime())
        ? due.toLocaleTimeString("zh-CN", {
            hour: "2-digit",
            minute: "2-digit",
            hour12: false
          })
        : "",
      done,
      completedOn: done ? date : "",
      completion: done
        ? {date, time: "", via: "backend"}
        : null,
      source: task.content || "",
      quadrant: "",
      steps: [],
      dueDate: "",
      dueTime: "",
      reminderDate: "",
      reminderTime: "",
      repeat: "",
      undelivered: []
    };
  }

  async function loadBackendTasks() {
    const body = await requestJson(
      `/api/v1/tasks?date=${encodeURIComponent(localToday())}`
    );
    const tasks = (body.data && body.data.tasks) || [];
    backendConnected = true;
    state.tasks = tasks.map(apiTaskToUi);
    state.dayOrder = state.dayOrder || {};
    save();
    render();
    markBackendState(tasks.length);
    return tasks.length;
  }

  function appendChat(role, text, channel = "H5") {
    state.chat = state.chat || [];
    state.chat.push({
      role,
      text,
      channel,
      time: clock()
    });
  }

  window.addEventListener(
    "click",
    async (event) => {
      const button = event.target.closest?.('[data-submit="chat-form"]');
      if (!button) return;
      const form = document.getElementById("chat-form");
      const textarea = form?.querySelector("textarea");
      const content = textarea?.value.trim() || "";
      if (!content) return;

      event.preventDefault();
      event.stopPropagation();
      event.stopImmediatePropagation();
      button.disabled = true;
      try {
        const response = await requestJson("/api/v1/turns", {
          method: "POST",
          headers: {"Content-Type": "application/json"},
          body: JSON.stringify({
            source: "h5",
            source_message_id: crypto.randomUUID(),
            content
          })
        });
        appendChat("user", content);
        appendChat(
          "assistant",
          response.data?.reply_text || "消息已收到。",
          "本地后端"
        );
        textarea.value = "";
        save();
        render();
        await loadBackendTasks();
        status("已通过本地后端保存");
      } catch (error) {
        status(`后端未连接：${error.message}。当前仍展示本地原型数据。`, "error");
      } finally {
        button.disabled = false;
      }
    },
    true
  );

  loadBackendTasks()
    .then((count) => {
      status(
        count
          ? `已连接本地后端，载入 ${count} 条真实事项`
          : "已连接本地后端；今天暂无事项，其他栏目仍是原型数据"
      );
    })
    .catch((error) => {
      backendConnected = false;
      status(`未连接后端，当前是组长原型示例数据：${error.message}`, "error");
    });

  const bridgeBaseRender = render;
  render = function() {
    bridgeBaseRender();
    markBackendState(state.tasks?.length ?? null);
  };
})();
