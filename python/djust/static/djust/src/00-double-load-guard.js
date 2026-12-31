// A second copy of the client in one page (a <script> in the base template and
// one djust injects) stops here. The build wraps every module in one function,
// so this `return` leaves it, and all modules share that function's scope.
if (window._djustClientLoaded) {
    if (globalThis.djustDebug) console.log('[LiveView] client.js already loaded, skipping duplicate initialization');
    return;
}
window._djustClientLoaded = true;
