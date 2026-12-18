"""Isolation entre entreprises et contrôle d'accès des vues documents / tableau de bord.

Chaque test met en scène deux entreprises : `company` (celle de `user`) et
`other_company` (celle d'`intruder`). Un utilisateur connecté ne doit jamais voir,
télécharger, supprimer ni rattacher quoi que ce soit à une facture qui n'est pas
la sienne.
"""

from datetime import date, timedelta

import pytest
from django.contrib.auth import get_user_model
from django.core.files.uploadedfile import SimpleUploadedFile
from django.urls import reverse

from accounts.models import Company, UserCompany
from core.models import Currency
from invoices.models import Client, Invoice, InvoiceDocument
from tasks.models import Task

User = get_user_model()

PDF = b"%PDF-1.4\n%%EOF"


@pytest.fixture
def currency(db):
    return Currency.objects.create(code="EUR", name="Euro", symbol="€")


def _company(name, ident):
    return Company.objects.create(
        name=name,
        identifier=ident,
        address="-",
        postal_code="75000",
        city="Paris",
        contact_email=f"{ident}@x.fr",
    )


def _user(username, company, role="admin"):
    u = User.objects.create_user(
        username=username, email=f"{username}@x.fr", password="pw", role=role
    )
    UserCompany.objects.create(user=u, company=company, is_primary=True)
    return u


def _invoice(company, user, currency, number):
    client = Client.objects.create(
        company=company, name=f"Client {number}", identifier=f"9{number:013d}"
    )
    return Invoice.objects.create(
        company=company,
        client=client,
        invoice_number=f"F-{number}",
        platform="manual",
        amount_ht=100,
        amount_ttc=120,
        vat_amount=20,
        currency=currency,
        issue_date=date.today(),
        due_date=date.today() + timedelta(days=30),
        status="draft",
        created_by=user,
    )


def _document(invoice, user, name="piece.pdf"):
    return InvoiceDocument.objects.create(
        invoice=invoice,
        document_type="invoice",
        file=SimpleUploadedFile(name, PDF),
        uploaded_by=user,
    )


@pytest.fixture
def world(db, currency):
    company = _company("Alpha", "11111111111111")
    other = _company("Beta", "22222222222222")
    user = _user("alice", company)
    readonly = _user("rita", company, role="readonly")
    intruder = _user("mallory", other)
    invoice = _invoice(company, user, currency, 1)
    other_invoice = _invoice(other, intruder, currency, 2)
    return {
        "company": company,
        "other": other,
        "user": user,
        "readonly": readonly,
        "intruder": intruder,
        "invoice": invoice,
        "other_invoice": other_invoice,
        "doc": _document(invoice, user),
        "other_doc": _document(other_invoice, intruder, "autre.pdf"),
    }


# ---------- téléchargement ----------


@pytest.mark.django_db
class TestDownloadDocument:
    def test_owner_company_can_download(self, client, world):
        client.force_login(world["user"])
        r = client.get(reverse("invoices:download_document", args=[world["doc"].id]))
        assert r.status_code == 200

    def test_other_company_gets_404(self, client, world):
        client.force_login(world["intruder"])
        r = client.get(reverse("invoices:download_document", args=[world["doc"].id]))
        assert r.status_code == 404

    def test_anonymous_redirected_to_login(self, client, world):
        r = client.get(reverse("invoices:download_document", args=[world["doc"].id]))
        assert r.status_code == 302 and "login" in r["Location"]

    def test_orphan_quick_upload_visible_only_to_uploader(self, client, world):
        orphan = InvoiceDocument.objects.create(
            invoice=None,
            document_type="other",
            file=SimpleUploadedFile("o.pdf", PDF),
            uploaded_by=world["user"],
        )
        client.force_login(world["user"])
        assert (
            client.get(
                reverse("invoices:download_document", args=[orphan.id])
            ).status_code
            == 200
        )
        client.force_login(world["intruder"])
        assert (
            client.get(
                reverse("invoices:download_document", args=[orphan.id])
            ).status_code
            == 404
        )


# ---------- suppression ----------


@pytest.mark.django_db
class TestDeleteDocument:
    def test_get_is_refused(self, client, world):
        """Plus de suppression par simple lien : GET → 405, le document reste."""
        client.force_login(world["user"])
        r = client.get(reverse("invoices:delete_document", args=[world["doc"].id]))
        assert r.status_code == 405
        assert InvoiceDocument.objects.filter(id=world["doc"].id).exists()

    def test_post_by_owner_company_deletes(self, client, world):
        client.force_login(world["user"])
        r = client.post(reverse("invoices:delete_document", args=[world["doc"].id]))
        assert r.status_code == 302
        assert not InvoiceDocument.objects.filter(id=world["doc"].id).exists()

    def test_post_by_other_company_is_404_and_keeps_document(self, client, world):
        client.force_login(world["intruder"])
        r = client.post(reverse("invoices:delete_document", args=[world["doc"].id]))
        assert r.status_code == 404
        assert InvoiceDocument.objects.filter(id=world["doc"].id).exists()

    def test_readonly_role_is_forbidden(self, client, world):
        client.force_login(world["readonly"])
        r = client.post(reverse("invoices:delete_document", args=[world["doc"].id]))
        assert r.status_code == 403
        assert InvoiceDocument.objects.filter(id=world["doc"].id).exists()

    def test_csrf_token_required(self, world):
        from django.test import Client as DjangoClient

        strict = DjangoClient(enforce_csrf_checks=True)
        strict.force_login(world["user"])
        r = strict.post(reverse("invoices:delete_document", args=[world["doc"].id]))
        assert r.status_code == 403
        assert InvoiceDocument.objects.filter(id=world["doc"].id).exists()


# ---------- dépôt ----------


@pytest.mark.django_db
class TestUploadDocument:
    def _post(self, client, invoice_id, filename="bon.pdf", content=PDF):
        return client.post(
            reverse("invoices:upload_document"),
            {
                "invoice": invoice_id,
                "document_type": "po",
                "file": SimpleUploadedFile(
                    filename, content, content_type="application/pdf"
                ),
            },
        )

    def test_cannot_attach_to_other_company_invoice(self, client, world):
        client.force_login(world["user"])
        before = world["other_invoice"].documents.count()
        r = self._post(client, world["other_invoice"].id)
        assert r.status_code == 200  # formulaire réaffiché avec erreur
        assert "invoice" in r.context["form"].errors
        assert world["other_invoice"].documents.count() == before

    def test_url_invoice_of_other_company_is_404(self, client, world):
        client.force_login(world["user"])
        r = client.get(
            reverse("invoices:upload_document", args=[world["other_invoice"].id])
        )
        assert r.status_code == 404

    def test_invoice_choices_limited_to_own_company(self, client, world):
        client.force_login(world["user"])
        r = client.get(reverse("invoices:upload_document"))
        ids = {inv.id for inv in r.context["form"].fields["invoice"].queryset}
        assert ids == {world["invoice"].id}

    def test_invalid_extension_rejected_before_save(self, client, world):
        client.force_login(world["user"])
        before = InvoiceDocument.objects.count()
        r = self._post(
            client, world["invoice"].id, filename="virus.exe", content=b"MZ..."
        )
        assert r.status_code == 200
        assert "file" in r.context["form"].errors
        assert InvoiceDocument.objects.count() == before

    def test_oversized_file_rejected_before_save(self, client, world):
        client.force_login(world["user"])
        before = InvoiceDocument.objects.count()
        r = self._post(
            client, world["invoice"].id, content=b"0" * (10 * 1024 * 1024 + 1)
        )
        assert "file" in r.context["form"].errors
        assert InvoiceDocument.objects.count() == before

    def test_readonly_role_is_forbidden(self, client, world):
        client.force_login(world["readonly"])
        assert self._post(client, world["invoice"].id).status_code == 403


# ---------- pages sans connexion ----------


@pytest.mark.django_db
@pytest.mark.parametrize(
    "name,args",
    [
        ("invoices:document_list", ()),
        ("invoices:invoice_detail", ("invoice",)),
        ("invoices:api_document_types", ()),
    ],
)
def test_anonymous_is_redirected_not_500(client, world, name, args):
    kwargs = [world[a].id for a in args]
    r = client.get(reverse(name, args=kwargs))
    assert r.status_code == 302 and "login" in r["Location"]


@pytest.mark.django_db
def test_invoice_detail_other_company_404(client, world):
    client.force_login(world["intruder"])
    assert (
        client.get(
            reverse("invoices:invoice_detail", args=[world["invoice"].id])
        ).status_code
        == 404
    )


# ---------- tableau de bord ----------


@pytest.mark.django_db
def test_dashboard_context_scoped_to_company(client, world):
    Task.objects.create(
        title="Mienne", company=world["company"], created_by=world["user"]
    )
    Task.objects.create(
        title="Pas la mienne", company=world["other"], created_by=world["intruder"]
    )
    client.force_login(world["user"])
    r = client.get(reverse("dashboard:dashboard"))
    assert r.status_code == 200
    ctx = r.context
    assert {i.id for i in ctx["invoices"]} == {world["invoice"].id}
    assert {t.title for t in ctx["tasks"]} == {"Mienne"}
    assert all(c.company_id == world["company"].id for c in ctx["clients"])


# ---------- tâches : objets liés ----------


@pytest.mark.django_db
def test_task_cannot_link_other_company_client(client, world):
    client.force_login(world["user"])
    r = client.post(
        reverse("tasks:create_task"),
        {
            "title": "Relance",
            "description": "-",
            "client": world["other_invoice"].client_id,
            "priority": 3,
        },
    )
    assert r.status_code in (200, 302)
    task = Task.objects.filter(title="Relance").first()
    assert task is not None
    assert task.client_id is None  # client d'une autre entreprise ignoré


# ---------- tâches : modification ----------


@pytest.mark.django_db
class TestTaskEdit:
    """task_edit applique le même cloisonnement que la création et l'assignation."""

    @pytest.fixture
    def task(self, world):
        own_client = world["invoice"].client
        return Task.objects.create(
            title="Relance Alpha",
            description="-",
            company=world["company"],
            created_by=world["user"],
            assigned_to=world["user"],
            client_id=own_client.id,
        )

    def _post(self, http, task, **fields):
        data = {"title": "Modifiée", "description": "-", "priority": 2, **fields}
        return http.post(reverse("tasks:task_edit", args=[task.id]), data)

    def test_cannot_link_other_company_client(self, client, world, task):
        client.force_login(world["user"])
        r = self._post(client, task, client=world["other_invoice"].client_id)
        assert r.status_code == 404
        task.refresh_from_db()
        assert task.client_id == world["invoice"].client_id
        assert task.title == "Relance Alpha"  # rien n'a été enregistré

    def test_cannot_assign_user_of_other_company(self, client, world, task):
        client.force_login(world["user"])
        r = self._post(client, task, assigned_to=world["intruder"].id)
        assert r.status_code == 404
        task.refresh_from_db()
        assert task.assigned_to == world["user"]
        assert task.title == "Relance Alpha"

    def test_unknown_or_malformed_ids_are_rejected(self, client, world, task):
        client.force_login(world["user"])
        assert self._post(client, task, category=999999).status_code == 404
        assert self._post(client, task, client="abc").status_code == 404
        task.refresh_from_db()
        assert task.title == "Relance Alpha"

    def test_edit_with_own_company_objects_works(self, client, world, task):
        client.force_login(world["user"])
        r = self._post(
            client,
            task,
            client=world["invoice"].client_id,
            assigned_to=world["readonly"].id,
        )
        assert r.status_code == 302
        task.refresh_from_db()
        assert task.title == "Modifiée"
        assert task.client_id == world["invoice"].client_id
        assert task.assigned_to == world["readonly"]


# ---------- tâches : compte en lecture seule ----------


@pytest.mark.django_db
class TestTaskReadonly:
    """Le rôle `readonly` consulte les tâches de son entreprise mais n'écrit rien."""

    @pytest.fixture
    def task(self, world):
        return Task.objects.create(
            title="Relance Alpha",
            description="-",
            company=world["company"],
            created_by=world["user"],
            assigned_to=world["readonly"],
        )

    def test_can_read(self, client, world, task):
        client.force_login(world["readonly"])
        assert client.get(reverse("tasks:task_list")).status_code == 200
        r = client.get(reverse("tasks:task_detail", args=[task.id]))
        assert r.status_code == 200
        assert reverse("tasks:task_edit", args=[task.id]) not in r.content.decode()

    def test_cannot_create(self, client, world):
        client.force_login(world["readonly"])
        url = reverse("tasks:create_task")
        assert client.get(url).status_code == 403
        r = client.post(url, {"title": "Interdite", "description": "-", "priority": 3})
        assert r.status_code == 403
        assert not Task.objects.filter(title="Interdite").exists()

    def test_cannot_edit(self, client, world, task):
        client.force_login(world["readonly"])
        url = reverse("tasks:task_edit", args=[task.id])
        assert client.get(url).status_code == 403
        r = client.post(url, {"title": "Modifiée", "description": "-", "priority": 1})
        assert r.status_code == 403
        task.refresh_from_db()
        assert task.title == "Relance Alpha"

    def test_cannot_change_status_comment_or_assign(self, client, world, task):
        client.force_login(world["readonly"])
        initial_status = task.status
        for name, data in [
            ("tasks:update_status", {"status": "completed"}),
            ("tasks:add_comment", {"comment": "Bonjour"}),
            ("tasks:assign", {"user_id": world["user"].id}),
        ]:
            r = client.post(reverse(name, args=[task.id]), data)
            assert r.status_code == 403, name
        task.refresh_from_db()
        assert task.status == initial_status
        assert task.assigned_to == world["readonly"]
        assert task.comments.count() == 0


# ---------- sonde de santé ----------


def test_health_endpoint_is_minimal(client, db):
    r = client.get("/health/")
    assert r.status_code == 200
    assert r.json() == {"status": "healthy"}


# ---------- tâches : assignation ----------


@pytest.mark.django_db
class TestTaskAssign:
    def test_admin_cannot_assign_task_of_other_company(self, client, world):
        task = Task.objects.create(
            title="Beta",
            description="-",
            company=world["other"],
            created_by=world["intruder"],
        )
        client.force_login(world["user"])  # admin de Alpha
        r = client.post(
            reverse("tasks:assign", args=[task.id]), {"user_id": world["user"].id}
        )
        assert r.status_code == 404
        task.refresh_from_db()
        assert task.assigned_to is None

    def test_cannot_assign_to_user_outside_company(self, client, world):
        task = Task.objects.create(
            title="Alpha",
            description="-",
            company=world["company"],
            created_by=world["user"],
        )
        client.force_login(world["user"])
        r = client.post(
            reverse("tasks:assign", args=[task.id]), {"user_id": world["intruder"].id}
        )
        assert r.status_code == 404
        task.refresh_from_db()
        assert task.assigned_to is None

    def test_assign_to_colleague_works(self, client, world):
        task = Task.objects.create(
            title="Alpha",
            description="-",
            company=world["company"],
            created_by=world["user"],
        )
        client.force_login(world["user"])
        r = client.post(
            reverse("tasks:assign", args=[task.id]), {"user_id": world["readonly"].id}
        )
        assert r.status_code == 200 and r.json()["success"]
        task.refresh_from_db()
        assert task.assigned_to == world["readonly"]
