(function () {
  "use strict";

  var config = document.getElementById("screen-refresh");
  var loadedRevision = config.getAttribute("data-revision");

  function checkRevision() {
    var request = new XMLHttpRequest();
    request.open("GET", "/widget/revision", true);
    request.timeout = 10000;
    request.onloadend = function () {
      var revision = request.responseText;
      if (request.status === 200 && /^[a-f0-9]{20}$/.test(revision) &&
          revision !== loadedRevision) {
        window.location.reload();
        return;
      }
      window.setTimeout(checkRevision, 60000);
    };
    request.send();
  }

  window.setTimeout(checkRevision, 60000);
}());
