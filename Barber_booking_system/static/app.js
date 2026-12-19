// The only JavaScript in the app. No inline scripts, no libraries.
// Stops double taps: once a form is submitted, its buttons are disabled.
document.addEventListener("submit", function (event) {
  var form = event.target;
  if (!form.hasAttribute("data-once")) return;
  var buttons = form.querySelectorAll("button[type=submit]");
  // Disable after the browser has collected the form data.
  setTimeout(function () {
    buttons.forEach(function (b) { b.disabled = true; });
  }, 0);
});

// If the visitor comes back with the Back button, make the buttons work again.
window.addEventListener("pageshow", function () {
  document.querySelectorAll("form[data-once] button[type=submit]").forEach(function (b) {
    b.disabled = false;
  });
});
