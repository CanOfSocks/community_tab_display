// Show post times in the reader's own time zone and language.
// Without JavaScript the server-rendered UTC text stays.
document.addEventListener('DOMContentLoaded', function () {
    var dateOnly = { year: 'numeric', month: 'short', day: 'numeric' };
    var dateTime = { year: 'numeric', month: 'short', day: 'numeric', hour: '2-digit', minute: '2-digit' };
    document.querySelectorAll('time[datetime]').forEach(function (el) {
        var date = new Date(el.getAttribute('datetime'));
        if (isNaN(date)) return;
        if (el.dataset.exact === '1') {
            el.textContent = date.toLocaleString(undefined, dateTime);
        } else {
            // estimated dates: the time of day would suggest a precision we don't have
            el.textContent = (el.dataset.approx === '1' ? '≈ ' : '') + date.toLocaleDateString(undefined, dateOnly);
        }
    });
});
