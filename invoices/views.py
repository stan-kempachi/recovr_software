import os

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.paginator import Paginator
from django.http import FileResponse, HttpResponseForbidden, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.views.decorators.http import require_POST

from accounts.utils import get_user_company

from .forms import InvoiceDocumentUploadForm
from .models import Invoice, InvoiceDocument
from .validators import validate_invoice_document


def _user_company_ids(user):
    return list(user.companies.values_list("company_id", flat=True))


def _readonly(user):
    return getattr(user, "role", "") == "readonly"


def _is_ajax(request):
    return request.headers.get("X-Requested-With") == "XMLHttpRequest"


@login_required
def upload_document(request, invoice_id=None):
    """Dépôt d'une pièce justificative, depuis la page dédiée ou le modal rapide.

    La facture cible, si elle est fournie (URL ou champ du formulaire), doit appartenir
    à une entreprise de l'utilisateur : le formulaire restreint le queryset, la vue
    vérifie l'identifiant de l'URL.
    """
    if _readonly(request.user):
        return HttpResponseForbidden("Compte en lecture seule.")

    company_ids = _user_company_ids(request.user)
    invoice = None
    if invoice_id:
        invoice = get_object_or_404(Invoice, id=invoice_id, company_id__in=company_ids)

    is_quick_upload = "is_quick_upload" in request.POST

    if request.method == "POST":
        form = InvoiceDocumentUploadForm(
            request.POST,
            request.FILES,
            invoice_id=invoice_id,
            is_quick_upload=is_quick_upload,
            company_ids=company_ids,
        )

        if form.is_valid():
            document = form.save(commit=False)
            document.uploaded_by = request.user
            document.save()

            validation_result = validate_invoice_document(document)

            if _is_ajax(request):
                return JsonResponse(
                    {
                        "success": True,
                        "message": f"Document '{document.get_document_type_display()}' téléchargé avec succès.",
                    }
                )

            if validation_result["is_valid"]:
                messages.success(
                    request,
                    f"Document '{document.get_document_type_display()}' téléchargé avec succès.",
                )
                if document.invoice:
                    document.invoice.update_compliance_status()
            else:
                messages.warning(
                    request,
                    f"Document téléchargé mais avec des avertissements: {validation_result['message']}",
                )

            if request.POST.get("source") == "dashboard":
                return redirect("dashboard:dashboard")
            if is_quick_upload and not document.invoice:
                return redirect("dashboard")
            if document.invoice:
                return redirect(
                    "invoices:invoice_detail", invoice_id=document.invoice.id
                )
            return redirect("invoices:document_list")

    else:
        form = InvoiceDocumentUploadForm(invoice_id=invoice_id, company_ids=company_ids)

    context = {"form": form, "invoice": invoice, "is_quick_upload": is_quick_upload}

    if _is_ajax(request):
        return render(request, "upload_document_partial.html", context)
    return render(request, "upload_document.html", context)


def _document_for_user(request, document_id):
    """Document accessible à l'utilisateur : rattaché à une de ses entreprises, ou
    déposé par lui sans facture (upload rapide orphelin)."""
    company_ids = _user_company_ids(request.user)
    qs = InvoiceDocument.objects.filter(
        invoice__company_id__in=company_ids
    ) | InvoiceDocument.objects.filter(invoice__isnull=True, uploaded_by=request.user)
    return get_object_or_404(qs.distinct(), id=document_id)


@login_required
def download_document(request, document_id):
    document = _document_for_user(request, document_id)
    return FileResponse(document.file, as_attachment=True)


@login_required
@require_POST
def delete_document(request, document_id):
    if _readonly(request.user):
        return HttpResponseForbidden("Compte en lecture seule.")

    document = _document_for_user(request, document_id)
    invoice_obj = document.invoice
    invoice_id = invoice_obj.id if invoice_obj else None

    if document.file and os.path.isfile(document.file.path):
        os.remove(document.file.path)

    document.delete()
    if invoice_obj:
        invoice_obj.update_compliance_status()

    if invoice_id:
        return redirect("invoices:invoice_detail", invoice_id=invoice_id)
    return redirect("invoices:document_list")


@login_required
def api_invoice_list(request):
    """Factures de l'utilisateur, pour le sélecteur du dépôt rapide."""
    invoices = Invoice.objects.filter(
        company_id__in=_user_company_ids(request.user)
    ).select_related("client")
    data = [
        {
            "id": invoice.id,
            "invoice_number": invoice.invoice_number,
            "client": {"id": invoice.client.id, "name": invoice.client.name},
        }
        for invoice in invoices
    ]
    return JsonResponse(data, safe=False)


@login_required
def api_document_types(request):
    document_types = [
        {"id": key, "name": value} for key, value in InvoiceDocument.DOC_TYPE_CHOICES
    ]
    return JsonResponse(document_types, safe=False)


@login_required
def document_list(request):
    """Documents des entreprises de l'utilisateur (plus ses dépôts rapides sans facture)."""
    company_ids = _user_company_ids(request.user)
    documents = (
        InvoiceDocument.objects.filter(invoice__company_id__in=company_ids)
        | InvoiceDocument.objects.filter(invoice__isnull=True, uploaded_by=request.user)
    ).distinct()
    if request.user.is_staff:
        documents = InvoiceDocument.objects.all()
    documents = documents.select_related("invoice", "uploaded_by").order_by(
        "-uploaded_at"
    )

    paginator = Paginator(documents, 20)
    page_obj = paginator.get_page(request.GET.get("page"))

    context = {
        "page_obj": page_obj,
        "documents": documents,
        "document_types": dict(InvoiceDocument.DOC_TYPE_CHOICES),
        "readonly": _readonly(request.user),
    }
    return render(request, "document_list.html", context)


@login_required
def invoice_detail(request, invoice_id):
    """Détail d'une facture et de ses pièces."""
    from .forms import InvoiceStatusForm

    invoice = get_object_or_404(
        Invoice, id=invoice_id, company_id__in=_user_company_ids(request.user)
    )
    invoice.compute_days_overdue()
    documents = invoice.documents.all().order_by("document_type")

    context = {
        "invoice": invoice,
        "documents": documents,
        "missing_documents": invoice.missing_documents(),
        "status_history": invoice.status_history.select_related("changed_by")[:20],
        "status_form": InvoiceStatusForm(initial={"status": invoice.status}),
        "readonly": _readonly(request.user),
        "company": get_user_company(request.user),
    }
    return render(request, "invoices/invoice_detail.html", context)
