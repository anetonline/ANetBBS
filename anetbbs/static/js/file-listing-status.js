// Only a first, pending listing reloads automatically. Keep edited forms intact.
if (document.querySelector('[data-file-listing-pending]')) {
    let formChanged = false;
    document.addEventListener('input', function () { formChanged = true; });
    document.addEventListener('change', function () { formChanged = true; });
    window.setTimeout(function () {
        if (!formChanged && !document.querySelector('input:focus, textarea:focus, select:focus')) {
            window.location.reload();
        }
    }, 5000);
}
