(function () {
  "use strict";

  var main = document.querySelector("main");
  var figure = main.querySelector("figure");
  var verse = figure.querySelector("blockquote");
  var reference = figure.querySelector("figcaption");

  function fitText() {
    figure.style.width = "";
    var padding = window.getComputedStyle(main);
    var height = window.innerHeight - parseFloat(padding.paddingTop) - parseFloat(padding.paddingBottom);
    var width = figure.getBoundingClientRect().width;
    if (width <= 0 || height <= 0) return;

    var verseRange = document.createRange();
    verseRange.selectNodeContents(verse);
    var referenceRange = document.createRange();
    referenceRange.selectNodeContents(reference);

    // Sök i tiondels pixlar. En hel textrad kräver minst teckenstorlekens höjd.
    var upper = Math.floor(height * 10);
    var lower = 1;
    while (lower < upper) {
      var size = Math.ceil((lower + upper) / 2);
      figure.style.fontSize = size / 10 + "px";
      var box = figure.getBoundingClientRect();
      if (box.height <= height &&
          verseRange.getBoundingClientRect().width <= box.width &&
          referenceRange.getBoundingClientRect().width <= box.width) {
        lower = size;
      } else {
        upper = size - 1;
      }
    }
    figure.style.fontSize = lower / 10 + "px";
    var textWidth = Math.max(
      verseRange.getBoundingClientRect().width, referenceRange.getBoundingClientRect().width
    );
    figure.style.width = Math.min(figure.getBoundingClientRect().width, Math.ceil(textWidth)) + "px";
  }

  function fitWithFonts() {
    fitText();
    if (document.fonts && document.fonts.ready) document.fonts.ready.then(fitText);
  }

  window.addEventListener("resize", fitText);
  window.addEventListener("load", fitText);
  fitWithFonts();
}());
