// Dashboard map with MarkerCluster + grid/split/map toggle + hover sync
// Carry the asset version onto the shared module's immutable cache entry.
const { addBasemap } = await import("./map-basemap.js" + new URL(import.meta.url).search);

const mapEl = document.getElementById("dashboard-map");
const resultsEl = document.getElementById("results");
const splitContainer = document.getElementById("split-container");
if (mapEl && resultsEl) {
  const toggleBtns = document.querySelectorAll(".view-toggle-btn");
  let dashMap = null;
  let cluster = null;
  let mapInitialized = false;

  function mapUnavailable() {
    if (dashMap) dashMap.remove();
    dashMap = null;
    if (splitContainer) splitContainer.classList.remove("split-active");
    resultsEl.hidden = false;
    mapEl.hidden = true;
    document.getElementById("map-status").hidden = false;
    toggleBtns.forEach(function (button) {
      const grid = button.dataset.view === "grid";
      button.classList.toggle("active", grid);
      button.setAttribute("aria-pressed", String(grid));
      button.disabled = !grid;
    });
  }

  // Fit tier thresholds (single source of truth in Python, injected via dashboard template)
  var fitTiers = (function () {
    var el = document.getElementById("fit-tiers-data");
    if (!el) return [{ min: 80, label: "Great Fit", tier_class: "fit-tier-great" }, { min: 60, label: "Good Fit", tier_class: "fit-tier-good" }, { min: 40, label: "Okay", tier_class: "fit-tier-okay" }, { min: 0, label: "Poor Fit", tier_class: "fit-tier-poor" }];
    try { return JSON.parse(el.textContent); } catch { return []; }
  })();

  function readMapData() {
    const el = document.getElementById("properties-map-data");
    if (!el) return [];
    try { return JSON.parse(el.textContent); }
    catch { return []; }
  }

  function buildPinnedSkeleton() {
    const s = document.createElement("div");
    s.className = "pinned-skeleton";
    s.setAttribute("aria-hidden", "true");
    const skelImage = document.createElement("div");
    skelImage.className = "skel-image";
    s.appendChild(skelImage);
    const skelBody = document.createElement("div");
    skelBody.className = "skel-body";
    ["skel-line-short", "skel-line-long", "skel-line-med"].forEach(function (cls) {
      const line = document.createElement("div");
      line.className = "skel-line " + cls;
      skelBody.appendChild(line);
    });
    s.appendChild(skelBody);
    const skelFooter = document.createElement("div");
    skelFooter.className = "skel-footer";
    for (let i = 0; i < 2; i++) {
      const pill = document.createElement("div");
      pill.className = "skel-pill";
      skelFooter.appendChild(pill);
    }
    s.appendChild(skelFooter);
    return s;
  }

  function createPricePillIcon(price, id, isOffMarket) {
    const formatted = "\u00A3" + Number(price).toLocaleString();
    const pill = document.createElement("div");
    pill.className = "price-pill" + (isOffMarket ? " price-pill-off-market" : "");
    pill.dataset.propertyId = id;
    pill.textContent = formatted;
    return L.divIcon({
      className: "price-pill-marker",
      html: pill,
      iconSize: null,
      iconAnchor: [30, 15],
      popupAnchor: [0, -18],
    });
  }

  function findPill(id) {
    return mapEl.querySelector('.price-pill[data-property-id="' + CSS.escape(id) + '"]');
  }

  function findCard(id) {
    return resultsEl.querySelector('.property-card[data-property-id="' + CSS.escape(id) + '"]');
  }

  function buildRichPopup(p) {
    const container = document.createElement("div");
    container.className = "map-popup";

    const beds = p.bedrooms === 0 ? "Studio" : p.bedrooms + " bed";
    const titleText = beds + " \u2014 " + (p.postcode || "Property");
    // Off-page homes get their thumbnail when the pinned card arrives. Reuse
    // that lookup so the map and grid share the same cached image.
    const cardImage = findCard(p.id)?.querySelector("img.card-image");
    if (cardImage) {
      const img = document.createElement("img");
      img.className = "map-popup-img";
      img.onerror = function () {
        // The cache may have changed since the card was rendered.
        if (p.image_url && img.getAttribute("src") !== p.image_url) {
          img.src = p.image_url;
        } else {
          img.remove();
        }
      };
      img.src = cardImage.getAttribute("src");
      img.alt = titleText;
      container.appendChild(img);
    }

    const title = document.createElement("a");
    title.className = "map-popup-title";
    title.href = p.url;
    title.textContent = titleText;
    container.appendChild(title);

    const meta = document.createElement("div");
    meta.className = "map-popup-meta";
    const price = document.createElement("strong");
    price.textContent = "\u00A3" + Number(p.price).toLocaleString();
    meta.appendChild(price);
    meta.appendChild(document.createTextNode(" pcm"));
    container.appendChild(meta);

    // Fit band pill. The score doesn't count rent, bedrooms or commute, so a home
    // that breaks one of those limits isn't named a good or great fit, as on its card.
    if (p.fit_score != null && typeof p.fit_score === "number" && !p.breaks_limit) {
      const pill = document.createElement("span");
      var tier = fitTiers.find(function(t) { return p.fit_score >= t.min; }) || fitTiers[fitTiers.length - 1];
      pill.className = "fit-tier-pill " + tier.tier_class;
      pill.textContent = tier.label;
      pill.style.marginTop = "4px";
      pill.style.display = "inline-block";
      container.appendChild(pill);
    }

    // One-line tagline
    if (p.one_line) {
      const tagline = document.createElement("div");
      tagline.className = "map-popup-meta";
      tagline.style.marginTop = "4px";
      tagline.textContent = p.one_line;
      container.appendChild(tagline);
    }

    // Commute pill
    const commutePill = document.createElement("span");
    commutePill.className = "commute-pill commute-estimate";
    if (p.commute_minutes > 0) {
      const minutes = document.createElement("span");
      minutes.className = "figure";
      minutes.textContent = p.commute_minutes + " min";
      commutePill.replaceChildren(minutes, " · estimate");
    } else {
      commutePill.textContent = "Commute unknown";
    }
    commutePill.title = "Saved route context is unverified. Check your route.";
    commutePill.style.marginTop = "6px";
    commutePill.style.display = "inline-block";
    container.appendChild(commutePill);

    // Value badge
    if (p.value_rating) {
      const badge = document.createElement("span");
      badge.className = "value-badge value-" + p.value_rating;
      badge.textContent = p.value_rating + " value (unverified)";
      badge.style.marginTop = "4px";
      badge.style.marginLeft = "4px";
      badge.style.display = "inline-block";
      container.appendChild(badge);
    }

    return container;
  }

  function attachMarkerEvents(marker, p) {
    let pendingPin = null;
    marker.on("mouseover", function () {
      const card = findCard(p.id);
      if (card) {
        card.classList.add("card-highlighted");
        card.scrollIntoView({ behavior: "smooth", block: "nearest" });
      }
    });
    marker.on("mouseout", function () {
      const card = findCard(p.id);
      if (card) card.classList.remove("card-highlighted");
    });
    marker.on("popupopen", async function () {
      const pill = findPill(p.id);
      if (pill) pill.classList.add("active");
      const card = findCard(p.id);
      const prev = resultsEl.querySelector(".pinned-card");
      if (prev && !prev.contains(card)) prev.remove();
      if (card) {
        card.scrollIntoView({ behavior: "smooth", block: "center" });
        card.classList.add("card-highlighted");
        setTimeout(function () { card.classList.remove("card-highlighted"); }, 2000);
        return;
      }
      // Card not on current page -- fetch and pin it at top of results
      const reducedMotion = window.matchMedia("(prefers-reduced-motion: reduce)").matches;
      const fadeMs = reducedMotion ? 0 : 300;

      // Build stable wrapper with skeleton inside
      const wrapper = document.createElement("div");
      pendingPin = wrapper;
      wrapper.className = "pinned-card";
      const dismiss = document.createElement("button");
      dismiss.className = "pinned-card-dismiss";
      dismiss.setAttribute("aria-label", "Dismiss pinned card");
      dismiss.textContent = "\u00d7";
      dismiss.onclick = function () { wrapper.remove(); };
      wrapper.appendChild(dismiss);
      const inner = document.createElement("div");
      inner.className = "pinned-card-inner";
      inner.appendChild(buildPinnedSkeleton());
      wrapper.appendChild(inner);
      resultsEl.insertBefore(wrapper, resultsEl.firstChild);
      resultsEl.scrollTop = 0;

      try {
        const r = await fetch("/property/" + encodeURIComponent(p.id) + "/card");
        if (!r.ok) throw new Error(r.status);
        const html = await r.text();
        // A new selection, dismissal or filter swap removes the old wrapper.
        // A late response must never scroll or redirect the user away.
        if (!wrapper.isConnected) return;
        // Fade out skeleton
        inner.classList.add("fade-out");
        setTimeout(function () {
          if (!wrapper.isConnected) return;
          // TRUST BOUNDARY: HTML from /property/{id}/card is server-rendered
          // with Jinja2 auto-escaping. DOMParser used instead of innerHTML;
          // content is trusted first-party markup.
          const parser = new DOMParser();
          const doc = parser.parseFromString(html, "text/html");
          inner.textContent = "";
          while (doc.body.firstChild) {
            inner.appendChild(doc.body.firstChild);
          }
          inner.classList.remove("fade-out");
          pendingPin = null;
          htmx.process(inner);
          const pinned = wrapper.querySelector(".property-card");
          if (pinned) {
            if (marker.isPopupOpen()) marker.getPopup().update();
            pinned.scrollIntoView({ behavior: "smooth", block: "center" });
            pinned.classList.add("card-highlighted");
            setTimeout(function () { pinned.classList.remove("card-highlighted"); }, 2000);
          }
        }, fadeMs);
      } catch {
        if (!wrapper.isConnected) return;
        pendingPin = null;
        wrapper.remove();
        window.location.href = "/property/" + encodeURIComponent(p.id);
      }
    });
    marker.on("popupclose", function () {
      // In map view the separate dismiss button is hidden. Retire the pending
      // wrapper so neither a late response nor a late error can act on it.
      if (pendingPin) pendingPin.remove();
      pendingPin = null;
      const pill = findPill(p.id);
      if (pill) pill.classList.remove("active");
    });
  }

  function buildMarkers(data) {
    if (cluster) dashMap.removeLayer(cluster);
    cluster = L.markerClusterGroup({ maxClusterRadius: 40 });

    for (let i = 0; i < data.length; i++) {
      const p = data[i];
      const icon = createPricePillIcon(p.price, p.id, p.is_off_market);
      const marker = L.marker([p.lat, p.lon], { icon: icon });
      // Setting img.src starts a request even for a detached popup element.
      marker.bindPopup(() => buildRichPopup(p), { maxWidth: 280, minWidth: 220 });
      attachMarkerEvents(marker, p);
      cluster.addLayer(marker);
    }

    dashMap.addLayer(cluster);
    if (data.length > 0) {
      dashMap.fitBounds(cluster.getBounds().pad(0.1));
    }
  }

  function initMap() {
    if (mapInitialized) return;
    if (!mapEl.dataset.mapKey || typeof L === "undefined") {
      mapUnavailable();
      return;
    }
    mapInitialized = true;

    const data = readMapData();
    if (data.length === 0) {
      mapUnavailable();
      return;
    }

    dashMap = L.map("dashboard-map").setView([51.545, -0.055], 13);
    addBasemap(dashMap, mapEl, mapUnavailable);

    buildMarkers(data);
  }

  // Card -> Marker hover sync (event delegation)
  resultsEl.addEventListener("mouseenter", function (e) {
    const card = e.target.closest(".property-card[data-property-id]");
    if (!card) return;
    const id = card.dataset.propertyId;
    const pill = findPill(id);
    if (pill) pill.classList.add("highlighted");
  }, true);

  resultsEl.addEventListener("mouseleave", function (e) {
    const card = e.target.closest(".property-card[data-property-id]");
    if (!card) return;
    const id = card.dataset.propertyId;
    const pill = findPill(id);
    if (pill) pill.classList.remove("highlighted");
  }, true);

  // HTMX map data sync: re-read JSON data element after swap
  document.addEventListener("htmx:afterSwap", function (e) {
    if (e.detail.target === resultsEl && dashMap && cluster) {
      const data = readMapData();
      buildMarkers(data);
    }
  });

  // View toggle: grid / split / map
  toggleBtns.forEach(function (btn) {
    btn.addEventListener("click", function () {
      const view = btn.dataset.view;

      toggleBtns.forEach(function (b) {
        b.classList.remove("active");
        b.setAttribute("aria-pressed", "false");
      });
      btn.classList.add("active");
      btn.setAttribute("aria-pressed", "true");

      if (view === "grid") {
        if (splitContainer) splitContainer.classList.remove("split-active");
        resultsEl.hidden = false;
        mapEl.hidden = true;
      } else if (view === "split") {
        const data = readMapData();
        if (data.length === 0) {
          // No map data -- fall back to grid-like display
          if (splitContainer) splitContainer.classList.remove("split-active");
          resultsEl.hidden = false;
          mapEl.hidden = true;
          return;
        }
        if (splitContainer) splitContainer.classList.add("split-active");
        resultsEl.hidden = false;
        mapEl.hidden = false;
        initMap();
        if (dashMap) dashMap.invalidateSize();
      } else if (view === "map") {
        if (splitContainer) splitContainer.classList.remove("split-active");
        resultsEl.hidden = true;
        mapEl.hidden = false;
        initMap();
        if (dashMap) dashMap.invalidateSize();
      }
    });
  });
}
