// "Copy page as Markdown" (overrides/partials/actions.html): copies the
// page's Markdown copy, index.md next to index.html, which mkdocs-llmstxt
// writes with the includes filled in. Runs again after each instant
// navigation, which replaces the page and its button.
document$.subscribe(function () {
  var button = document.querySelector("[data-copy-page]");
  if (!button) {
    return;
  }
  var label = button.getAttribute("title");

  function markdown() {
    var page = window.location.href.split("#")[0].split("?")[0];
    return fetch(new URL("index.md", page)).then(function (response) {
      if (!response.ok) {
        throw new Error("no Markdown copy: HTTP " + response.status);
      }
      return response.text();
    });
  }

  function copy() {
    // Safari copies only inside the click: give it the pending text.
    if (window.ClipboardItem && navigator.clipboard.write) {
      var text = markdown().then(function (body) {
        return new Blob([body], { type: "text/plain" });
      });
      return navigator.clipboard.write([new ClipboardItem({ "text/plain": text })]);
    }
    return markdown().then(function (body) {
      return navigator.clipboard.writeText(body);
    });
  }

  function tell(message) {
    if (window.alert$) {
      window.alert$.next(message);
    }
    button.setAttribute("title", message);
    setTimeout(function () {
      button.setAttribute("title", label);
    }, 2000);
  }

  button.addEventListener("click", function () {
    copy().then(
      function () {
        tell("Page copied as Markdown");
      },
      function () {
        tell("Could not copy the page");
      },
    );
  });
});
