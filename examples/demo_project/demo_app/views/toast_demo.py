"""
Toast component demonstration view.
"""
from django.shortcuts import render


def toast_demo(request):
    """Demonstrate the Toast component with various configurations."""
    from djust.components.components import Toast

    # duration=0 keeps a toast on the page; the default is 3 seconds.
    context = {
        "success_toast": Toast.success("Your changes have been saved!", duration=0),
        "info_toast": Toast.info("New updates are available for download.", duration=0),
        "warning_toast": Toast.warning(
            "Please review your input before submitting.", duration=0
        ),
        "error_toast": Toast.error("The request could not be processed.", duration=0),
        "no_close_toast": Toast(
            "This toast has no close button.", duration=0, dismissible=False
        ),
    }

    return render(request, "demos/toast_demo.html", context)
