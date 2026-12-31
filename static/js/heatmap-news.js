// A one-time card on the booking page that introduces the heat map. Closing it is remembered on the device.
(function initializeHeatmapNews(){
  'use strict';

  const DISMISS_KEY = 'vf_heatmap_news_dismissed';
  const SHOW_THROUGH = '2027-01-30'; // last day the card appears; delete the card after this date

  let dismissedInMemory = false;
  let shown = false;
  let available = false;

  // Pure helpers, exposed for tests.
  function localDay(date){
    const pad = (value) => String(value).padStart(2, '0');
    return date.getFullYear() + '-' + pad(date.getMonth() + 1) + '-' + pad(date.getDate());
  }

  function shouldShow(heatmapOn, dismissed, day){
    return heatmapOn === true && !dismissed && day <= SHOW_THROUGH;
  }

  function readDismissed(){
    if (dismissedInMemory) return true;
    try { return window.localStorage.getItem(DISMISS_KEY) === '1'; } catch (error) { return false; }
  }

  function render(){
    const card = document.getElementById('heatmap-news');
    if (!card) return;
    const visible = shouldShow(available, readDismissed(), localDay(new Date()));
    card.hidden = !visible;
    if (visible && !shown) {
      shown = true;
      if (window.VFInstall) window.VFInstall.refresh(); // hides the Home Screen card if it is already up
    }
  }

  function dismiss(){
    dismissedInMemory = true;
    try { window.localStorage.setItem(DISMISS_KEY, '1'); } catch (error) { /* storage blocked: stay closed for this page view only */ }
    render();
  }

  function update(heatmapOn){
    available = heatmapOn;
    render();
  }

  window.VFHeatmapNews = {update, hasShown: () => shown, shouldShow, localDay};

  ['heatmap-news-open', 'heatmap-news-dismiss'].forEach((id) => {
    const control = document.getElementById(id);
    if (control) control.addEventListener('click', dismiss);
  });

  // The page can finish signing in before this file loads, so read what it already decided.
  const link = document.getElementById('heatmap-link');
  update(!!link && link.hidden === false);
})();
