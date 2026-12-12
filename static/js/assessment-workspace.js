(() => {
  "use strict";

  const workspace = document.querySelector(".assessment-workspace");
  if (!workspace) return;
  const entry = document.getElementById("assessment-entry");
  const list = document.getElementById("item-list");
  const current = list.querySelector("[aria-current]");
  const mobile = window.matchMedia("(max-width: 900px)");
  const positionKey = ["assessment", workspace.dataset.account, location.pathname, workspace.dataset.level].join(":");
  const error = document.getElementById("item-error");
  const level = document.querySelector(".level-link[aria-current]");
  if (level) level.parentElement.scrollLeft = level.offsetLeft - level.parentElement.clientWidth / 2;

  list.addEventListener("click", (event) => {
    if (!event.target.closest(".item-link")) return;
    sessionStorage.setItem(positionKey, mobile.matches ? window.scrollY : list.scrollTop);
  });

  window.addEventListener("pageshow", (event) => {
    if (event.persisted) return;
    if (error) {
      history.replaceState(null, "", current.href);
      error.focus();
      error.scrollIntoView({block: "center"});
      return;
    }
    const position = Number(sessionStorage.getItem(positionKey));
    if (!mobile.matches) {
      list.scrollTop = position;
      if (current.offsetTop < list.scrollTop || current.offsetTop + current.offsetHeight > list.scrollTop + list.clientHeight) {
        list.scrollTop = current.offsetTop - list.clientHeight / 3;
      }
    }
    if (workspace.classList.contains("show-detail")) {
      entry.focus({preventScroll: true});
      entry.scrollIntoView();
    } else if (mobile.matches && new URLSearchParams(location.search).has("list")) {
      window.scrollTo(0, position);
      current.focus({preventScroll: true});
      const bounds = current.getBoundingClientRect();
      if (bounds.top < document.querySelector(".app-header").offsetHeight || bounds.bottom > window.innerHeight) {
        current.scrollIntoView({block: "center"});
      }
    }
  });

  const statement = entry.querySelector("textarea[name=statement]");
  if (statement?.required) {
    statement.addEventListener("input", () => {
      statement.setCustomValidity(statement.value.trim() ? "" : "请填写说明。");
    });
  }
  window.addEventListener("beforeunload", (event) => {
    if (!entry.querySelector("form[data-dirty]")) return;
    event.preventDefault();
    event.returnValue = true;
  });

  const evidenceMessage = entry.querySelector(".evidence-message");
  entry.addEventListener("submit", async (event) => {
    const form = event.target;
    if (!form.matches("[data-evidence-form]")) return;
    event.preventDefault();
    event.stopPropagation();
    const evidence = document.getElementById("item-evidence");
    if (evidence.hasAttribute("aria-busy")) return;
    evidence.setAttribute("aria-busy", "true");
    form.closest(".modal-backdrop")?.querySelector("[data-modal-close]").click();
    evidenceMessage.classList.remove("failed");
    evidenceMessage.textContent = "正在更新佐证材料…";
    const buttons = entry.querySelectorAll("button[type=submit], [data-modal-open]");
    buttons.forEach(button => { button.disabled = true; });
    try {
      const response = await fetch(form.action, {method: "POST", body: new FormData(form)});
      const page = new DOMParser().parseFromString(await response.text(), "text/html");
      const updated = page.getElementById("item-evidence");
      if (!response.ok || !updated || page.querySelector(".assessment-workspace").dataset.item !== workspace.dataset.item) {
        throw new Error("更新失败，请刷新页面后核对佐证材料。");
      }
      evidence.replaceWith(updated);
      const submit = page.getElementById("submit-modal");
      if (submit) document.getElementById("submit-modal")?.replaceWith(submit);
      const messages = Array.from(page.querySelectorAll(".toast > span"), node => node.textContent);
      evidenceMessage.textContent = messages.join(" ");
      evidenceMessage.classList.toggle("failed", Boolean(page.querySelector(".toast.error")));
    } catch (failure) {
      evidenceMessage.textContent = "更新失败，请先保存自评，再刷新页面核对佐证材料。";
      evidenceMessage.classList.add("failed");
    } finally {
      evidence.removeAttribute("aria-busy");
      buttons.forEach(button => { button.disabled = false; });
      evidenceMessage.focus();
    }
  }, true);
})();
