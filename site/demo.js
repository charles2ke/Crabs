// Turns the recorded demo steps into tabs. Without JavaScript every step stays
// visible, one after another.
(function () {
  "use strict";

  var demo = document.querySelector("[data-demo]");
  var steps = demo ? Array.prototype.slice.call(demo.querySelectorAll(".step")) : [];
  if (steps.length < 2) {
    return;
  }

  var current = 0;
  var tablist = document.createElement("div");
  tablist.className = "tabs";
  tablist.setAttribute("role", "tablist");
  tablist.setAttribute("aria-label", "Demo steps");

  var tabs = steps.map(function (step, index) {
    var tab = document.createElement("button");
    tab.type = "button";
    tab.className = "tab";
    tab.id = step.id + "-tab";
    tab.textContent = step.getAttribute("data-label");
    tab.setAttribute("role", "tab");
    tab.setAttribute("aria-controls", step.id);
    tab.addEventListener("click", function () {
      select(index, false);
    });
    tablist.appendChild(tab);

    step.setAttribute("role", "tabpanel");
    step.setAttribute("aria-labelledby", tab.id);
    step.tabIndex = 0;
    return tab;
  });

  var nav = document.createElement("div");
  nav.className = "step-nav";
  var previous = navButton("Previous", "Previous step", -1);
  var position = document.createElement("span");
  position.className = "step-position";
  position.setAttribute("aria-live", "polite");
  var next = navButton("Next", "Next step", 1);
  nav.appendChild(previous);
  nav.appendChild(position);
  nav.appendChild(next);

  function navButton(text, label, offset) {
    var button = document.createElement("button");
    button.type = "button";
    button.className = "button";
    button.textContent = text;
    button.setAttribute("aria-label", label);
    button.addEventListener("click", function () {
      select(current + offset, false);
    });
    return button;
  }

  function select(index, focusTab) {
    current = Math.max(0, Math.min(index, tabs.length - 1));
    tabs.forEach(function (tab, i) {
      var selected = i === current;
      tab.setAttribute("aria-selected", selected ? "true" : "false");
      tab.tabIndex = selected ? 0 : -1;
      steps[i].hidden = !selected;
    });
    var focused = document.activeElement;
    previous.disabled = current === 0;
    next.disabled = current === tabs.length - 1;
    // Keep keyboard focus when the button just pressed becomes disabled.
    if (focused === previous && previous.disabled) {
      next.focus();
    } else if (focused === next && next.disabled) {
      previous.focus();
    }
    position.textContent = "Step " + (current + 1) + " of " + tabs.length;
    if (focusTab) {
      tabs[current].focus();
    }
  }

  tablist.addEventListener("keydown", function (event) {
    var index = tabs.indexOf(event.target);
    var target;
    if (index < 0) {
      return;
    }
    if (event.key === "ArrowRight") {
      target = (index + 1) % tabs.length;
    } else if (event.key === "ArrowLeft") {
      target = (index - 1 + tabs.length) % tabs.length;
    } else if (event.key === "Home") {
      target = 0;
    } else if (event.key === "End") {
      target = tabs.length - 1;
    } else {
      return;
    }
    event.preventDefault();
    select(target, true);
  });

  demo.insertBefore(tablist, steps[0]);
  demo.appendChild(nav);
  demo.classList.add("is-enhanced");
  select(0, false);
})();
