"""A submitted form saves an unticked checkbox, which the client sends as ``""``."""

from __future__ import annotations

from django import forms

from djust import LiveView
from djust.forms import FormMixin
from djust.testing import LiveViewTestClient
from djust.wizard import WizardMixin


class SettingsForm(forms.Form):
    title = forms.CharField()
    news = forms.BooleanField(required=False)
    tags = forms.MultipleChoiceField(
        required=False, choices=[("x", "X")], widget=forms.CheckboxSelectMultiple
    )


class SettingsView(FormMixin, LiveView):
    template = "<div dj-root>{{ form_data.news }}</div>"
    form_class = SettingsForm

    def form_valid(self, form):
        self._saved = form.cleaned_data


class SettingsWizard(WizardMixin, LiveView):
    template = "<div dj-root>{{ step_data.news }}</div>"
    wizard_steps = [{"name": "one", "title": "One", "form_class": SettingsForm}]

    def on_wizard_complete(self, step_data):
        self._saved = step_data


def test_submit_form_saves_the_untick():
    client = LiveViewTestClient(SettingsView)
    client.mount()
    view = client.view_instance
    view.form_data = {"title": "a", "news": True}
    view.submit_form(title="a", news="")
    assert view._saved["news"] is False
    assert not view.form_data["news"]


def test_a_single_choice_group_is_emptied():
    client = LiveViewTestClient(SettingsView)
    client.mount()
    view = client.view_instance
    view.submit_form(title="a", tags=["x"])
    assert view._saved["tags"] == ["x"]
    view.submit_form(title="a", tags="")
    assert view._saved["tags"] == []


def test_the_wizard_stores_the_untick():
    client = LiveViewTestClient(SettingsWizard)
    client.mount()
    view = client.view_instance
    view.submit_wizard(title="a", news="on")
    assert view.wizard_step_data["one"]["news"] == "on"
    view.submit_wizard(title="a", news="")
    assert not view.wizard_step_data["one"]["news"]
