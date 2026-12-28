import requests
import json
from concurrent.futures import ThreadPoolExecutor, wait, FIRST_COMPLETED
from datetime import datetime, timedelta
from dateutil.relativedelta import relativedelta
from types import SimpleNamespace
from collections import defaultdict
from sqlalchemy import desc, cast, Date, func, or_, and_, text, bindparam
from sqlalchemy.dialects import mysql
from app.backend.db.models import (
    DteModel,
    Dte2Model,
    BranchOfficeModel,
    CustomerModel,
    SupplierModel,
    CommuneModel,
    TotalDtesToBeSentModel,
    CustomerDteItemModel,
    DteReferenceModel,
)
from app.backend.classes.helper_class import HelperClass
from app.backend.classes.customer_class import CustomerClass
from app.backend.classes.whatsapp_class import WhatsappClass
from app.backend.classes.customer_ticket_class import CustomerTicketClass, is_document_simplefactura_v2
from app.backend.classes.customer_bill_class import CustomerBillClass
from app.backend.classes.customer_ticket_bill_class import CustomerTicketBillClass
from app.backend.classes.dte_pxq_amounts import dte_totals_from_net, pxq_net_total_from_items


# Clases auxiliares para simulación de datos de formulario
class FormDataSimulator:
    def __init__(self, dte, massive_emit: bool = False):
        self.massive_emit = bool(massive_emit)
        self.branch_office_id = dte.branch_office_id
        self.rut = dte.rut
        # chip_id en dtes: 1 = con chip (+$5.000 al documento/pago).
        # amount = estacionamiento bruto SIN chip (para líneas LibreDTE).
        # Si dtes.total ya incluye chip, se resta aquí.
        total = int(getattr(dte, "total", 0) or 0)
        self.chip_id = int(getattr(dte, "chip_id", 0) or 0)
        category_id = int(getattr(dte, "category_id", 1) or 1)
        if self.chip_id == 1 and category_id != 3:
            self.amount = max(0, total - 5000)
        else:
            self.amount = total
        self.will_save = 0  # No guardar, solo generar
        self.id = dte.id  # Necesario para customer_bill_class
        # Emisión masiva: categoría 1 estándar o 3 grupal (conserva quantity e ítems en BD).
        if massive_emit:
            cid = getattr(dte, "category_id", None)
            if cid == 3:
                self.category_id = 3
                self.quantity = getattr(dte, "quantity", None)
            else:
                self.category_id = 1
                self.quantity = None
        else:
            # Orden de compra (factura 33): pre_generate_bill necesita los mismos datos que store/generate
            self.category_id = getattr(dte, "category_id", None)
            self.quantity = getattr(dte, "quantity", None)
        self.payment_term_id = int(getattr(dte, "payment_term_id", None) or 1)
        if self.payment_term_id not in (1, 2):
            self.payment_term_id = 1

class CreditNoteFormDataSimulator:
    def __init__(self, dte_id, reason_id=1):
        self.id = dte_id
        self.reason_id = reason_id

class DteClass:
    def __init__(self, db):
        self.db = db

    def _v2_folio_pool_dte_ids(self, dte_ids):
        ids = [int(i) for i in (dte_ids or []) if i not in (None, "", 0)]
        if not ids:
            return set()
        stmt = text(
            "SELECT DISTINCT dte_id FROM folios "
            "WHERE dte_id IN :dte_ids AND dte_id > 0 "
            "AND document_type_id IN (33, 39)"
        ).bindparams(bindparam("dte_ids", expanding=True))
        rows = self.db.execute(stmt, {"dte_ids": ids}).scalars().all()
        return {int(r) for r in rows if r is not None}

    def _massive_send_category_filter(self, category_id=0):
        """Filtro por categoría DTE: 1 normal, 2 referencias, 3 PXQ. 0 = todas."""
        cid = int(category_id or 0)
        if cid > 0:
            return DteModel.category_id == cid
        return DteModel.category_id.in_([1, 2, 3])

    @staticmethod
    def _massive_send_nc_periods(months_back=2):
        """Período actual y `months_back` meses hacia atrás (para NC pendientes)."""
        now = datetime.now()
        year, month = now.year, now.month
        periods = []
        for _ in range(months_back + 1):
            periods.append(f"{year:04d}-{month:02d}")
            month -= 1
            if month == 0:
                month = 12
                year -= 1
        return periods

    def _massive_send_status_filter(self, dte_type_id=0):
        """
        Status y período pendientes por tipo; 0 incluye documentos normales y NC.
        Boletas/facturas: solo período actual. NC: período actual y 2 meses atrás,
        porque una NC pendiente de un mes anterior sigue siendo trabajo pendiente.
        """
        tid = int(dte_type_id or 0)
        current_period = datetime.now().strftime('%Y-%m')
        nc_condition = and_(
            DteModel.status_id.in_([2, 14]),
            DteModel.period.in_(self._massive_send_nc_periods()),
        )
        if tid == 61:
            return nc_condition
        if tid == 0:
            return or_(
                and_(DteModel.dte_type_id == 61, nc_condition),
                and_(
                    DteModel.dte_type_id.in_([33, 39]),
                    DteModel.status_id == 2,
                    DteModel.period == current_period,
                ),
            )
        return and_(DteModel.status_id == 2, DteModel.period == current_period)

    def _prepare_massive_emit_category(self, dte):
        """Normaliza a categoría 1 salvo facturas/boletas grupales (3), que se conservan."""
        cid = getattr(dte, "category_id", None)
        if cid == 3:
            return
        if cid != 1:
            dte.category_id = 1
            dte.quantity = None
            self.db.add(dte)
            self.db.commit()
            self.db.refresh(dte)

    def _pin_massive_standard_category(self, dte):
        """Compat: delega en _prepare_massive_emit_category."""
        self._prepare_massive_emit_category(dte)

    @staticmethod
    def _whatsapp_v2_accepted(whatsapp_response) -> bool:
        if not whatsapp_response or not isinstance(whatsapp_response, dict):
            return False
        if whatsapp_response.get("whatsapp_accepted") == "accepted":
            return True
        return (
            whatsapp_response.get("status") == "success"
            and int(whatsapp_response.get("status_code") or 0) == 200
        )

    def _ensure_v2_whatsapp_pdf(self, dte, max_attempts=4, delay_sec=2):
        """SimpleFactura puede tardar unos segundos en publicar el PDF tras emitir."""
        import time

        folio = int(getattr(dte, "folio", 0) or 0)
        if folio <= 0:
            return None
        dte_type_id = int(getattr(dte, "dte_type_id", 39) or 39)
        ticket_cls = CustomerTicketClass(self.db)
        last_result = None
        for attempt in range(1, max_attempts + 1):
            last_result = ticket_cls.save_simplefactura_pdf_ticket(
                folio,
                dte_type_id=dte_type_id,
            )
            if last_result.get("status") == "success" and last_result.get("url"):
                print(
                    f"[massive] PDF listo folio={folio} intento={attempt}",
                    flush=True,
                )
                return last_result["url"]
            if attempt < max_attempts:
                print(
                    f"[massive] PDF folio={folio} intento={attempt} falló, "
                    f"reintento en {delay_sec}s: {last_result}",
                    flush=True,
                )
                time.sleep(delay_sec)
        print(
            f"[massive] PDF folio={folio} no disponible tras {max_attempts} intentos: {last_result}",
            flush=True,
        )
        return None

    def _resolve_massive_whatsapp(self, dte, whatsapp_class, generation_result=None):
        """
        WhatsApp en envío masivo (una sola vez, tras emisión y PDF).
        Boletas/facturas v2: send_v2_invoice con PDF reintentado y orden Klap.
        """
        whatsapp_class = whatsapp_class or WhatsappClass(self.db)
        try:
            self.db.refresh(dte)
        except Exception:
            pass

        dte_type_id = int(getattr(dte, "dte_type_id", 0) or 0)
        folio = int(getattr(dte, "folio", 0) or 0)
        if dte_type_id in (33, 39) and folio > 0:
            pdf_url = self._ensure_v2_whatsapp_pdf(dte)
            print(
                f"[massive] WhatsApp v2 folio={folio} tipo={dte_type_id} "
                f"dte_id={getattr(dte, 'id', None)} pdf={'OK' if pdf_url else 'MISSING'}",
                flush=True,
            )
            return whatsapp_class.send_v2_invoice(dte, dte.rut, pdf_url=pdf_url)

        return whatsapp_class.send(dte, dte.rut)

    def _resolve_original_dte_for_nc(self, nc_dte):
        """DTE boleta/factura (33/39) anulado por una NC pendiente (denied_folio)."""
        denied = getattr(nc_dte, "denied_folio", None)
        if denied in (None, "", 0):
            return None
        try:
            denied_int = int(denied)
        except (TypeError, ValueError):
            denied_int = None
        filters = [DteModel.dte_type_id.in_([33, 39])]
        if denied_int is not None:
            filters.append(
                or_(DteModel.folio == denied_int, DteModel.folio == str(denied).strip())
            )
        else:
            filters.append(DteModel.folio == str(denied).strip())
        q = self.db.query(DteModel).filter(*filters)
        original = (
            q.filter(DteModel.status_id == 4)
            .order_by(DteModel.id.desc())
            .first()
        )
        if not original:
            original = q.order_by(DteModel.id.desc()).first()
        return original

    def _generate_massive_credit_note(self, nc_pending_dte):
        """
        Emite NC en masivo: SimpleFactura v2 si el documento referenciado es v2
        (folio pool / Klap / dte_version_id); si no, LibreDTE (ciclo actual).
        """
        original_dte = self._resolve_original_dte_for_nc(nc_pending_dte)
        reason_id = int(getattr(nc_pending_dte, "reason_id", None) or 1)

        if original_dte and is_document_simplefactura_v2(self.db, original_dte):
            ref_type = int(original_dte.dte_type_id)
            print(
                f"[massive-nc] v2 SimpleFactura NC pending_id={nc_pending_dte.id} "
                f"ref folio={original_dte.folio} tipo={ref_type}",
                flush=True,
            )
            form = CreditNoteFormDataSimulator(original_dte.id, reason_id=reason_id)
            result = CustomerTicketClass(self.db).store_credit_note_v2(
                form,
                ref_dte_type=ref_type,
                negative_amounts=(ref_type == 33),
                is_massive_sending=True,
                pending_nc_dte_id=nc_pending_dte.id,
            )
            if result.get("status") != "success":
                return {
                    "status": "error",
                    "message": result.get("message") or "Error emitir NC v2",
                    "details": result,
                }
            self.db.refresh(nc_pending_dte)
            return {
                "status": "success",
                "message": "Nota de crédito v2 generada",
                "folio": result.get("folio"),
                "email": result.get("email"),
                "nc_channel": "simplefactura_v2",
            }

        print(
            f"[massive-nc] LibreDTE NC pending_id={nc_pending_dte.id} "
            f"denied_folio={getattr(nc_pending_dte, 'denied_folio', None)}",
            flush=True,
        )
        customer_ticket_bill_class = CustomerTicketBillClass(self.db)
        credit_note_form = CreditNoteFormDataSimulator(nc_pending_dte.id, reason_id=reason_id)
        folio = customer_ticket_bill_class.store_credit_note(
            credit_note_form,
            rol_id=1,
            is_massive_sending=True,
        )
        if isinstance(folio, dict) and folio.get("status") == "error":
            return folio
        if folio and folio != "Error generating credit note":
            self.db.refresh(nc_pending_dte)
            if not nc_pending_dte.folio:
                nc_pending_dte.folio = folio
                nc_pending_dte.status_id = 5
                self.db.commit()
                self.db.refresh(nc_pending_dte)
            return {
                "status": "success",
                "message": "Nota de crédito LibreDTE generada",
                "folio": folio,
                "nc_channel": "libredte",
            }
        return {"status": "error", "message": "No se pudo generar la nota de crédito"}

    def validate_old_dte(self, folio, rut, dte_version_id):
        try:
            folio_count = self.db.query(DteModel).filter(DteModel.folio == folio).filter(DteModel.rut == rut).filter(DteModel.dte_version_id == dte_version_id).count()
            
            if folio_count > 1:
                return 1  # Retorna 1 si hay menos de 100 folios
            else:
                return 0  # Retorna 0 si hay 100 o más folios
        
        except Exception as e:
            # Captura cualquier error y retorna el mensaje de error
            error_message = str(e)
            return f"Error: {error_message}"

    def get_old_dtes(self):
        try:
            # Construir la consulta base con los filtros aplicados
            query = self.db.query(
                DteModel.id, 
                DteModel.branch_office_id, 
                DteModel.folio, 
                DteModel.total, 
                DteModel.entrance_hour,
                DteModel.exit_hour,
                DteModel.added_date,
                BranchOfficeModel.branch_office
            ).outerjoin(
                BranchOfficeModel, BranchOfficeModel.id == DteModel.branch_office_id
            ).filter(
                *filters
            ).order_by(
                desc(DteModel.added_date),
                desc(DteModel.entrance_hour),
                desc(DteModel.exit_hour)
            )

            # Si se solicita paginación
            if page > 0:
                # Calcular el total de registros
                total_items = query.count()
                print(query.statement.compile(dialect=mysql.dialect(), compile_kwargs={"literal_binds": True}))

                total_pages = (total_items + items_per_page - 1) // items_per_page
                print(total_pages)
                if page < 1 or page > total_pages:
                    return {"status": "error", "message": "Invalid page number"}

                # Aplicar paginación en la consulta
                data = query.offset((page - 1) * items_per_page).limit(items_per_page).all()

                if not data:
                    return {"status": "error", "message": "No data found"}

                # Serializar los datos
                serialized_data = [{
                    "id": dte.id,
                    "branch_office_id": dte.branch_office_id,
                    "folio": dte.folio,
                    "total": dte.total,
                    "entrance_hour": dte.entrance_hour,
                    "exit_hour": dte.exit_hour,
                    "added_date": dte.added_date.strftime('%d-%m-%Y') if dte.added_date else None,
                    "branch_office": dte.branch_office
                } for dte in data]

                return {
                    "total_items": total_items,
                    "total_pages": total_pages,
                    "current_page": page,
                    "items_per_page": items_per_page,
                    "data": serialized_data
                }

            # Si no se solicita paginación, traer todos los datos
            else:
                data = query.all()

                # Serializar los datos
                serialized_data = [{
                    "id": dte.id,
                    "branch_office_id": dte.branch_office_id,
                    "folio": dte.folio,
                    "total": dte.total,
                    "entrance_hour": dte.entrance_hour,
                    "exit_hour": dte.exit_hour,
                    "added_date": dte.added_date.strftime('%d-%m-%Y') if dte.added_date else None,
                    "branch_office": dte.branch_office
                } for dte in data]

                return serialized_data

        except Exception as e:
            error_message = str(e)
            return {"status": "error", "message": error_message}


    def get_all(self, folio=None, branch_office_id=None, rut=None, customer=None, since=None, until=None, amount=None, supervisor_id=None, status_id=None, page=0, items_per_page=10):
        try:
            # Inicialización de filtros dinámicos
            filters = []
            if folio is not None:
                filters.append(DteModel.folio == folio) 
            if branch_office_id is not None:
                filters.append(DteModel.branch_office_id == branch_office_id)
            if rut is not None:
                filters.append(DteModel.rut == rut)
            if customer is not None:
                filters.append(DteModel.customer.like(f"%{customer}%"))
            if until is not None:
                filters.append(DteModel.added_date >= until)  # Fecha desde
            if since is not None:
                filters.append(DteModel.added_date <= since)  # Fecha hasta
            if amount is not None:
                filters.append(DteModel.total == amount)
            if supervisor_id is not None:
                filters.append(DteModel.supervisor_id == supervisor_id)
            if status_id is not None:
                filters.append(DteModel.status_id == status_id)

            # Construir la consulta base con los filtros aplicados
            query = self.db.query(
                DteModel.id, 
                DteModel.branch_office_id, 
                DteModel.folio, 
                DteModel.total, 
                DteModel.entrance_hour,
                DteModel.exit_hour,
                DteModel.added_date,
                BranchOfficeModel.branch_office
            ).outerjoin(
                BranchOfficeModel, BranchOfficeModel.id == DteModel.branch_office_id
            ).filter(
                *filters
            ).order_by(
                desc(DteModel.added_date),
                desc(DteModel.entrance_hour),
                desc(DteModel.exit_hour)
            )

            # Si se solicita paginación
            if page > 0:
                # Calcular el total de registros
                total_items = query.count()
                print(query.statement.compile(dialect=mysql.dialect(), compile_kwargs={"literal_binds": True}))

                total_pages = (total_items + items_per_page - 1) // items_per_page
                print(total_pages)
                if page < 1 or page > total_pages:
                    return {"status": "error", "message": "Invalid page number"}

                # Aplicar paginación en la consulta
                data = query.offset((page - 1) * items_per_page).limit(items_per_page).all()

                if not data:
                    return {"status": "error", "message": "No data found"}

                # Serializar los datos
                serialized_data = [{
                    "id": dte.id,
                    "branch_office_id": dte.branch_office_id,
                    "folio": dte.folio,
                    "total": dte.total,
                    "entrance_hour": dte.entrance_hour,
                    "exit_hour": dte.exit_hour,
                    "added_date": dte.added_date.strftime('%d-%m-%Y') if dte.added_date else None,
                    "branch_office": dte.branch_office
                } for dte in data]

                return {
                    "total_items": total_items,
                    "total_pages": total_pages,
                    "current_page": page,
                    "items_per_page": items_per_page,
                    "data": serialized_data
                }

            # Si no se solicita paginación, traer todos los datos
            else:
                data = query.all()

                # Serializar los datos
                serialized_data = [{
                    "id": dte.id,
                    "branch_office_id": dte.branch_office_id,
                    "folio": dte.folio,
                    "total": dte.total,
                    "entrance_hour": dte.entrance_hour,
                    "exit_hour": dte.exit_hour,
                    "added_date": dte.added_date.strftime('%d-%m-%Y') if dte.added_date else None,
                    "branch_office": dte.branch_office
                } for dte in data]

                return serialized_data

        except Exception as e:
            error_message = str(e)
            return {"status": "error", "message": error_message}

    def get_all_with_customer(
        self,
        rol_id,
        supervisor_rut,
        folio=None,
        branch_office_id=None,
        rut=None,
        customer=None,
        period=None,
        amount=None,
        supervisor_id=None,
        status_id=None,
        dte_version_id=None,
        page=0,
        items_per_page=10,
        sii_status_id=None,
    ):
        try:
            from app.backend.classes.dte_sii_status_class import serialize_dte_sii_fields

            if rol_id == 1 or rol_id == 2:
                # Filtros dinámicos
                filters = []
                if folio:
                    filters.append(DteModel.folio == folio)
                if branch_office_id:
                    filters.append(DteModel.branch_office_id == branch_office_id)
                if rut:
                    filters.append(DteModel.rut == rut)
                if customer:
                    filters.append(CustomerModel.customer.like(f"%{customer}%"))
                if period:
                    filters.append(DteModel.period == period)
                if amount:
                    filters.append(DteModel.total == amount)
                if supervisor_id:
                    filters.append(DteModel.supervisor_id == supervisor_id)
                if status_id:
                    filters.append(DteModel.status_id == status_id)
                if sii_status_id is not None and sii_status_id != "":
                    filters.append(DteModel.sii_status_id == int(sii_status_id))

                filters.append(DteModel.rut != None)

                if dte_version_id is not None:
                    filters.append(DteModel.dte_version_id == dte_version_id)

                # Condición fija: incluir emitidos, pagados y con comprobante en revisión
                filters.append(DteModel.status_id.in_([4, 5, 16]))

                # Construcción de la consulta
                query = self.db.query(
                    DteModel.id,
                    DteModel.branch_office_id,
                    DteModel.folio,
                    DteModel.total,
                    DteModel.period,
                    DteModel.entrance_hour,
                    DteModel.exit_hour,
                    DteModel.status_id,
                    DteModel.payment_date,
                    DteModel.sii_status_id,
                    DteModel.sii_track_id,
                    DteModel.sii_rejection_reason,
                    DteModel.sii_status_checked_at,
                    CustomerModel.rut,
                    CustomerModel.customer,
                    DteModel.dte_type_id,
                    DteModel.added_date,
                    BranchOfficeModel.branch_office
                ).outerjoin(
                    BranchOfficeModel, BranchOfficeModel.id == DteModel.branch_office_id
                ).outerjoin(
                    CustomerModel, CustomerModel.rut == DteModel.rut
                ).filter(
                    *filters
                ).order_by(
                    DteModel.id.desc()
                )
            elif rol_id == 4:
                # Filtros dinámicos
                filters = []
                if folio:
                    filters.append(DteModel.folio == folio)
                if branch_office_id:
                    filters.append(DteModel.branch_office_id == branch_office_id)
                if rut:
                    filters.append(DteModel.rut == rut)
                if customer:
                    filters.append(CustomerModel.customer.like(f"%{customer}%"))
                if period:
                    filters.append(DteModel.period == period)
                if amount:
                    filters.append(DteModel.total == amount)
                if supervisor_id:
                    filters.append(DteModel.supervisor_id == supervisor_id)
                if status_id:
                    filters.append(DteModel.status_id == status_id)
                if sii_status_id is not None and sii_status_id != "":
                    filters.append(DteModel.sii_status_id == int(sii_status_id))

                filters.append(DteModel.rut != None)

                if dte_version_id is not None:
                    filters.append(DteModel.dte_version_id == dte_version_id)

                # Condición fija: incluir emitidos, pagados y con comprobante en revisión
                filters.append(DteModel.status_id.in_([4, 5, 16]))

                # Construcción de la consulta
                query = self.db.query(
                    DteModel.id,
                    DteModel.branch_office_id,
                    DteModel.folio,
                    DteModel.total,
                    DteModel.period,
                    DteModel.entrance_hour,
                    DteModel.exit_hour,
                    DteModel.status_id,
                    DteModel.payment_date,
                    DteModel.sii_status_id,
                    DteModel.sii_track_id,
                    DteModel.sii_rejection_reason,
                    DteModel.sii_status_checked_at,
                    CustomerModel.rut,
                    CustomerModel.customer,
                    DteModel.dte_type_id,
                    DteModel.added_date,
                    BranchOfficeModel.branch_office
                ).outerjoin(
                    BranchOfficeModel, BranchOfficeModel.id == DteModel.branch_office_id
                ).outerjoin(
                    CustomerModel, CustomerModel.rut == DteModel.rut
                ).filter(
                    *filters
                ).filter(
                    BranchOfficeModel.principal_supervisor == supervisor_rut
                ).order_by(
                    DteModel.id.desc()
                )

            # Paginación
            total_items = query.count()

            if total_items == 0:
                return {
                    "status": "ok",
                    "message": "No data found",
                    "data": [],
                    "total_items": 0,
                    "total_pages": 0,
                    "current_page": page,
                }

            total_pages = (total_items + items_per_page - 1) // items_per_page

            if page < 1 or page > total_pages:
                return {"status": "error", "message": "Invalid page number"}

            offset = (page - 1) * items_per_page
            data = query.offset(offset).limit(items_per_page).all()

            v2_folio_pool_ids = self._v2_folio_pool_dte_ids([d.id for d in data])

            # Mostrar consulta generada
            print(query.statement.compile(dialect=mysql.dialect(), compile_kwargs={"literal_binds": True}))

            # Mostrar rango de elementos
            start_item = offset + 1
            end_item = min(offset + items_per_page, total_items)
            print(f"Mostrando resultados del {start_item} al {end_item} de {total_items}")

            # Serializar resultados
            serialized_data = [{
                "id": dte.id,
                "branch_office_id": dte.branch_office_id,
                "folio": dte.folio,
                "dte_type_id": dte.dte_type_id,
                "total": dte.total,
                "period": dte.period,
                "customer": dte.customer,
                "rut": dte.rut,
                "entrance_hour": dte.entrance_hour,
                "payment_date": dte.payment_date,
                "status_id": dte.status_id,
                "exit_hour": dte.exit_hour,
                "added_date": dte.added_date.strftime('%d-%m-%Y') if dte.added_date else None,
                "branch_office": dte.branch_office,
                "v2_emit": dte.id in v2_folio_pool_ids,
                **serialize_dte_sii_fields(dte),
            } for dte in data]

            return {
                "status": "ok",
                "total_items": total_items,
                "total_pages": total_pages,
                "current_page": page,
                "items_per_page": items_per_page,
                "from_item": start_item,
                "to_item": end_item,
                "data": serialized_data
            }

        except Exception as e:
            return {"status": "error", "message": str(e)}


    def get_all_with_customer_to_review(
        self,
        folio=None,
        branch_office_id=None,
        rut=None,
        customer=None,
        period=None,
        amount=None,
        supervisor_id=None,
        status_id=None,
        dte_version_id=None,
        page=0,
        items_per_page=10
    ):
        try:
            # Filtros dinámicos
            filters = []
            if folio:
                filters.append(DteModel.folio == folio)
            if branch_office_id:
                filters.append(DteModel.branch_office_id == branch_office_id)
            if rut:
                filters.append(DteModel.rut == rut)
            if customer:
                filters.append(CustomerModel.customer.like(f"%{customer}%"))
            if period:
                filters.append(DteModel.period == period)
            if amount:
                filters.append(DteModel.total == amount)
            if supervisor_id:
                filters.append(DteModel.supervisor_id == supervisor_id)
            if status_id:
                filters.append(DteModel.status_id == status_id)

            filters.append(DteModel.rut != None)

            if dte_version_id is not None:
                filters.append(DteModel.dte_version_id == dte_version_id)

            # Condición fija: status_id IN (4, 5)
            filters.append(DteModel.status_id.in_([16]))

            # Construcción de la consulta
            query = self.db.query(
                DteModel.id,
                DteModel.branch_office_id,
                DteModel.folio,
                DteModel.total,
                DteModel.entrance_hour,
                DteModel.exit_hour,
                DteModel.status_id,
                DteModel.payment_date,
                CustomerModel.rut,
                CustomerModel.customer,
                DteModel.dte_type_id,
                DteModel.added_date,
                BranchOfficeModel.branch_office
            ).outerjoin(
                BranchOfficeModel, BranchOfficeModel.id == DteModel.branch_office_id
            ).outerjoin(
                CustomerModel, CustomerModel.rut == DteModel.rut
            ).filter(
                *filters
            ).order_by(
                DteModel.id.desc()
            )

            # Paginación
            total_items = query.count()

            if total_items == 0:
                return {
                    "status": "ok",
                    "message": "No data found",
                    "data": [],
                    "total_items": 0,
                    "total_pages": 0,
                    "current_page": page,
                }

            total_pages = (total_items + items_per_page - 1) // items_per_page

            if page < 1 or page > total_pages:
                return {"status": "error", "message": "Invalid page number"}

            offset = (page - 1) * items_per_page
            data = query.offset(offset).limit(items_per_page).all()

            # Mostrar consulta generada
            print(query.statement.compile(dialect=mysql.dialect(), compile_kwargs={"literal_binds": True}))

            # Mostrar rango de elementos
            start_item = offset + 1
            end_item = min(offset + items_per_page, total_items)
            print(f"Mostrando resultados del {start_item} al {end_item} de {total_items}")

            # Serializar resultados
            serialized_data = [{
                "id": dte.id,
                "branch_office_id": dte.branch_office_id,
                "folio": dte.folio,
                "dte_type_id": dte.dte_type_id,
                "total": dte.total,
                "customer": dte.customer,
                "rut": dte.rut,
                "entrance_hour": dte.entrance_hour,
                "payment_date": dte.payment_date,
                "status_id": dte.status_id,
                "exit_hour": dte.exit_hour,
                "added_date": dte.added_date.strftime('%d-%m-%Y') if dte.added_date else None,
                "branch_office": dte.branch_office
            } for dte in data]

            return {
                "status": "ok",
                "total_items": total_items,
                "total_pages": total_pages,
                "current_page": page,
                "items_per_page": items_per_page,
                "from_item": start_item,
                "to_item": end_item,
                "data": serialized_data
            }

        except Exception as e:
            return {"status": "error", "message": str(e)}
        
    def upload_deposit_transfer(self, form_data, support):
        # Crear una nueva instancia de ContractModel
        dte = self.db.query(DteModel).filter(DteModel.id == form_data.dte_id).first()
        dte.status_id = 16
        dte.payment_type_id = form_data.payment_type_id
        dte.payment_amount = form_data.deposited_amount
        dte.payment_number = form_data.payment_number
        dte.payment_date = form_data.deposit_date
        dte.support = support

        try:
            self.db.commit()
            self.db.refresh(dte)
            return {"status": "success", "message": "Dte updated successfully"}
        except Exception as e:
            self.db.rollback()
            return {"status": "error", "message": f"Error: {str(e)}"}
        
    def get_received_tributary_documents(self, folio=None, branch_office_id=None, rut=None, supplier=None, since=None, until=None, amount=None, supervisor_id=None, status_id=None, dte_type_id=None, dte_version_id=None, page=1, items_per_page=10, status_ids=None):
        try:
            # page=0 desde el front invalidaba siempre la paginación (page < 1)
            if page is None or page < 1:
                page = 1

            def _filled(val):
                if val is None:
                    return False
                if isinstance(val, str) and val.strip() == "":
                    return False
                return True

            # Inicialización de filtros dinámicos
            filters = []
            if _filled(folio):
                try:
                    filters.append(DteModel.folio == int(str(folio).strip()))
                except (ValueError, TypeError):
                    filters.append(DteModel.folio == folio)
            if branch_office_id is not None:
                filters.append(DteModel.branch_office_id == branch_office_id)
            if _filled(rut):
                filters.append(DteModel.rut == str(rut).strip())
            if _filled(supplier):
                filters.append(SupplierModel.supplier.like(f"%{str(supplier).strip()}%"))
            if _filled(until):
                filters.append(DteModel.added_date <= str(until).strip())
            if _filled(since):
                filters.append(DteModel.added_date >= str(since).strip())
            if _filled(amount):
                try:
                    filters.append(DteModel.total == int(str(amount).strip()))
                except (ValueError, TypeError):
                    filters.append(DteModel.total == amount)
            if _filled(supervisor_id):
                try:
                    filters.append(DteModel.supervisor_id == int(str(supervisor_id).strip()))
                except (ValueError, TypeError):
                    filters.append(DteModel.supervisor_id == supervisor_id)
            if status_ids:
                try:
                    ids = [int(s) for s in status_ids if s is not None]
                except (TypeError, ValueError):
                    ids = []
                if ids:
                    filters.append(DteModel.status_id.in_(ids))
            elif status_id is not None:
                filters.append(DteModel.status_id == status_id)
            if dte_type_id is not None:
                filters.append(DteModel.dte_type_id == dte_type_id)
            else:
                # Mismo criterio que ReceivedTributaryDocumentClass.get_all (facturas/boletas recibidas)
                filters.append(DteModel.dte_type_id.in_([33, 34, 39, 61]))

            filters.append(DteModel.rut != None)
            # Recibidos: misma versión que el resto del módulo (2). Si no viene, no usar IS NULL.
            effective_version = 2 if dte_version_id is None else dte_version_id
            filters.append(DteModel.dte_version_id == effective_version)

            # Construir la consulta base con los filtros aplicados
            query = self.db.query(
                DteModel.id,
                DteModel.branch_office_id,
                DteModel.folio,
                DteModel.total,
                DteModel.entrance_hour,
                DteModel.exit_hour,
                DteModel.status_id,
                DteModel.payment_date,
                DteModel.payment_type_id,
                DteModel.payment_comment,
                DteModel.payment_number,
                DteModel.period,
                DteModel.rut.label("issuer_rut"),
                SupplierModel.rut,
                SupplierModel.supplier,
                DteModel.added_date,
                BranchOfficeModel.branch_office,
            ).outerjoin(
                BranchOfficeModel, BranchOfficeModel.id == DteModel.branch_office_id
            ).outerjoin(
                SupplierModel, SupplierModel.rut == DteModel.rut
            ).filter(
                *filters
            ).order_by(
                DteModel.id.desc()
            )

            def _mysql_sql(statement):
                return str(
                    statement.compile(
                        dialect=mysql.dialect(),
                        compile_kwargs={"literal_binds": True},
                    )
                )

            # Paginación
            total_items = query.count()

            if total_items == 0:
                return {
                    "status": "ok",
                    "message": "No data found",
                    "data": [],
                    "total_items": 0,
                    "total_pages": 0,
                    "current_page": page,
                    "mysql_base": _mysql_sql(query.statement),
                }

            total_pages = (total_items + items_per_page - 1) // items_per_page

            if page < 1 or page > total_pages:
                return {"status": "error", "message": "Invalid page number"}

            offset = (page - 1) * items_per_page
            paged = query.offset(offset).limit(items_per_page)
            data = paged.all()

            mysql_base = _mysql_sql(query.statement)
            mysql_paged = _mysql_sql(paged.statement)
            print(mysql_paged)

            start_item = offset + 1
            end_item = min(offset + items_per_page, total_items)
            print(f"Mostrando resultados del {start_item} al {end_item} de {total_items}")


            # Serializar los resultados (payment_date / period para historial de pagos por proveedor)
            def _serialize_payment_date(raw):
                if raw is None:
                    return None
                if hasattr(raw, "strftime"):
                    return raw.strftime("%Y-%m-%d")
                s = str(raw).strip()
                return s if s else None

            serialized_data = [{
                "id": dte.id,
                "branch_office_id": dte.branch_office_id,
                "folio": dte.folio,
                "total": dte.total,
                "supplier": dte.supplier,
                "rut": dte.issuer_rut,
                "entrance_hour": dte.entrance_hour,
                "status_id": dte.status_id,
                "exit_hour": dte.exit_hour,
                "payment_date": _serialize_payment_date(dte.payment_date),
                "payment_type_id": dte.payment_type_id,
                "payment_comment": dte.payment_comment if dte.payment_comment else None,
                "payment_number": dte.payment_number if dte.payment_number else None,
                "period": dte.period if dte.period else None,
                "added_date": dte.added_date.strftime('%d-%m-%Y') if dte.added_date else None,
                "branch_office": dte.branch_office
            } for dte in data]

            return {
                "total_items": total_items,
                "total_pages": total_pages,
                "current_page": page,
                "items_per_page": items_per_page,
                "data": serialized_data,
                "mysql_base": mysql_base,
                "mysql_paged": mysql_paged,
            }

        except Exception as e:
            error_message = str(e)
            return {"status": "error", "message": error_message}

    def import_by_rut(self, rut):
        url = "https://libredte.cl/api/dte/dte_emitidos/buscar/76063822"
        token = "JXou3uyrc7sNnP2ewOCX38tWZ6BTm4D1"

        # Calcular fecha desde 2 meses atrás
        two_months_ago = datetime.now() - relativedelta(months=2)
        since_date = two_months_ago.strftime("%Y-%m-01")

        payload = json.dumps({
            "receptor": rut,
            "fecha_desde": since_date
        })

        headers = {
            'Accept': 'application/json',
            'Authorization': f'Bearer {token}'
        }

        print(payload)

        response = requests.post(url, headers=headers, data=payload)

        try:
            data = response.json()
            print("Respuesta recibida:", data)

            # Si la respuesta es una lista directamente
            if isinstance(data, list):
                dtes = data
            # Si la respuesta es un dict con clave "dtes"
            elif isinstance(data, dict) and "dtes" in data:
                dtes = data["dtes"]
            else:
                print("No se encontraron documentos o formato inesperado.")
                return

            if not dtes:
                print("No se encontraron documentos para ese RUT.")
                return

            print(f"Se encontraron {len(dtes)} documentos para el RUT {rut}:\n")
            for dte in dtes:
                customer = self.db.query(CustomerModel).filter(CustomerModel.rut == rut).first()

                if not customer:
                    url = "https://libredte.cl/api/dte/contribuyentes/info/" + str(rut)

                    payload={}

                    response = requests.request("GET", url, headers=headers, data=payload)

                    print(response.text)

                    data = response.json()
                    print("Información del contribuyente:")
                    print(f"RUT: {data.get('rut')}-{data.get('dv')}")
                    print(f"Razón Social: {data.get('razon_social')}")
                    print(f"Giro: {data.get('giro')}")
                    print(f"Actividad Económica: {data.get('actividad_economica')}")
                    print(f"Teléfono: {data.get('telefono')}")
                    print(f"Email: {data.get('email')}")
                    print(f"Dirección: {data.get('direccion')}")
                    print(f"Comuna: {data.get('comuna')} ({data.get('comuna_glosa')})")
                    print(f"Última Modificación: {data.get('modificado')}")

                    raw_phone = data.get("telefono", "")
                    cleaned_phone = raw_phone.replace("+56", "").replace(" ", "").strip()

                    commune_data = self.db.query(CommuneModel).filter(
                                    func.lower(CommuneModel.commune).like(f"%{data.get('comuna_glosa', '').lower()}%")
                                ).first()
            
                    store_customer = CustomerModel(
                        rut=rut,
                        region_id=commune_data.region_id,
                        commune_id=commune_data.id,
                        customer=data.get('razon_social'),
                        address=data.get('direccion'),
                        activity=data.get('giro', ''),
                        phone=cleaned_phone,
                        email=data.get('email'),
                        added_date=datetime.now()
                    )

                    self.db.add(store_customer)

                    try:
                        self.db.commit()
                        print(f"Cliente {dte.get('razon_social', 'Cliente Desconocido')} guardado correctamente.")
                    except Exception as e:
                        error_message = str(e)
                        print(f"Error al guardar el cliente {dte.get('razon_social', 'Cliente Desconocido')}: {error_message}")

                print(f"""
                    Tipo: {dte.get('tipo')}
                    Folio: {dte.get('folio')}
                    Razón Social: {dte.get('razon_social')}
                    Fecha: {dte.get('fecha')}
                    Total: {dte.get('total')}
                    Estado: {dte.get('estado')}
                    Track ID: {dte.get('track_id')}
                    Usuario: {dte.get('usuario')}
                    ¿Tiene XML?: {"Sí" if dte.get("has_xml") else "No"}
                    -----------------------------
                                    """)

                dte_qty = self.db.query(DteModel).filter(DteModel.folio == dte.get('folio')).filter(DteModel.dte_version_id == 1).count()

                if dte_qty == 0:
                    if dte.get('tipo') == 'Factura electrónica':
                        dte_type_id = 33
                    elif dte.get('tipo') == 'Boleta electrónica':
                        dte_type_id = 39
                    elif dte.get('tipo') == 'Nota de crédito electrónica':
                        dte_type_id = 61
                    
                    branch_office = self.db.query(BranchOfficeModel).filter(
                            BranchOfficeModel.dte_code == dte.get('sucursal_sii')
                        ).first()

                    validate_dte_existence = self.db.query(DteModel).filter(
                            DteModel.rut == rut,
                            DteModel.dte_type_id == dte_type_id,
                            DteModel.dte_version_id == 1,
                            DteModel.period == datetime.now().strftime('%Y-%m'),
                            DteModel.folio == dte.get('folio'),
                        ).count()

                    branch_office_qty = self.db.query(BranchOfficeModel).filter(
                            BranchOfficeModel.dte_code == dte.get('sucursal_sii')
                        ).count()
        
                    if validate_dte_existence == 0 and branch_office_qty > 0:
                        store_dte = DteModel(
                            branch_office_id=branch_office.id,
                            cashier_id=0,
                            dte_type_id=dte_type_id,
                            dte_version_id=1,
                            status_id=4,
                            folio=dte.get('folio'),
                            rut=rut,
                            cash_amount=dte.get('total'),
                            card_amount=0,
                            subtotal=round(dte.get('total')/1.19),
                            tax=dte.get('total') - round(dte.get('total')/1.19),
                            discount=0,
                            total=dte.get('total'),
                            ticket_serial_number=0,
                            ticket_hour=0,
                            ticket_transaction_number=0,
                            ticket_dispenser_number=0,
                            ticket_number=0,
                            ticket_station_number=0,
                            ticket_sa=0,
                            ticket_correlative=0,
                            entrance_hour='',
                            exit_hour='',
                            period=datetime.now().strftime('%Y-%m'),
                            added_date=dte.get('fecha')
                        )

                        self.db.add(store_dte)

                    try:
                        self.db.commit()
                        print(f"DTE con folio {dte.get('folio')} guardado correctamente.")
                    except Exception as e:
                        error_message = str(e)
                        print(f"Error al guardar el DTE con folio {dte.get('folio')}: {error_message}")
                else:
                    print(f"El DTE con folio {dte.get('folio')} ya existe en la base de datos.")

        except json.JSONDecodeError:
            print("La respuesta no es un JSON válido:")
            print(response.text)

    def refresh_import_by_rut(self):
        customers = self.db.query(CustomerModel).filter(CustomerModel.rut != '66666666-6').all()
        for customer in customers:
            print(customer.rut)
            rut = customer.rut
            url = "https://libredte.cl/api/dte/dte_emitidos/buscar/76063822"
            token = "JXou3uyrc7sNnP2ewOCX38tWZ6BTm4D1"

            payload = json.dumps({
                "receptor": rut,
                "fecha_desde": datetime.now().strftime("%Y-%m-01")
            })

            headers = {
                'Accept': 'application/json',
                'Authorization': f'Bearer {token}'
            }

            response = requests.post(url, headers=headers, data=payload)

            try:
                data = response.json()
                print("Respuesta recibida:", data)

                dtes = None  # Evita error de variable no definida

                if isinstance(data, list):
                    dtes = data
                elif isinstance(data, dict) and "dtes" in data:
                    dtes = data["dtes"]
                else:
                    print("No se encontraron documentos o formato inesperado.")

                if not dtes:
                    print("No se encontraron documentos para ese RUT.")
                    continue  # Salta al siguiente cliente

                print(f"Se encontraron {len(dtes)} documentos para el RUT {rut}:\n")
                for dte in dtes:
                    customer = self.db.query(CustomerModel).filter(CustomerModel.rut == rut).first()

                    if not customer:
                        info_url = "https://libredte.cl/api/dte/contribuyentes/info/" + str(rut)
                        response = requests.get(info_url, headers=headers)
                        data = response.json()

                        print("Información del contribuyente:")
                        print(f"RUT: {data.get('rut')}-{data.get('dv')}")
                        print(f"Razón Social: {data.get('razon_social')}")
                        print(f"Giro: {data.get('giro')}")
                        print(f"Actividad Económica: {data.get('actividad_economica')}")
                        print(f"Teléfono: {data.get('telefono')}")
                        print(f"Email: {data.get('email')}")
                        print(f"Dirección: {data.get('direccion')}")
                        print(f"Comuna: {data.get('comuna')} ({data.get('comuna_glosa')})")

                        raw_phone = data.get("telefono", "")
                        cleaned_phone = raw_phone.replace("+56", "").replace(" ", "").strip()

                        commune_data = self.db.query(CommuneModel).filter(
                            func.lower(CommuneModel.commune).like(f"%{data.get('comuna_glosa', '').lower()}%")
                        ).first()

                        store_customer = CustomerModel(
                            rut=rut,
                            region_id=commune_data.region_id if commune_data else None,
                            commune_id=commune_data.id if commune_data else None,
                            customer=data.get('razon_social'),
                            address=data.get('direccion'),
                            activity=data.get('giro', ''),
                            phone=cleaned_phone,
                            email=data.get('email'),
                            added_date=datetime.now()
                        )

                        self.db.add(store_customer)
                        try:
                            self.db.commit()
                            print(f"Cliente {dte.get('razon_social', 'Cliente Desconocido')} guardado correctamente.")
                        except Exception as e:
                            print(f"Error al guardar el cliente: {str(e)}")

                    print(f"""
                            Tipo: {dte.get('tipo')}
                            Folio: {dte.get('folio')}
                            Razón Social: {dte.get('razon_social')}
                            Fecha: {dte.get('fecha')}
                            Total: {dte.get('total')}
                            Estado: {dte.get('estado')}
                            Track ID: {dte.get('track_id')}
                            Usuario: {dte.get('usuario')}
                            ¿Tiene XML?: {"Sí" if dte.get("has_xml") else "No"}
                            -----------------------------
                            """)

                    dte_qty = self.db.query(DteModel).filter(DteModel.folio == dte.get('folio')).count()
                    if dte_qty == 0:
                        if dte.get('tipo') == 'Factura electrónica':
                            dte_type_id = 33
                        elif dte.get('tipo') == 'Boleta electrónica':
                            dte_type_id = 39
                        elif dte.get('tipo') == 'Nota de crédito electrónica':
                            dte_type_id = 61
                        else:
                            continue  # Tipo desconocido

                        branch_office = self.db.query(BranchOfficeModel).filter(
                            BranchOfficeModel.dte_code == dte.get('sucursal_sii')
                        ).first()

                        validate_dte_existence = self.db.query(DteModel).filter(
                            DteModel.rut == rut,
                            DteModel.dte_type_id == dte_type_id,
                            DteModel.dte_version_id == 1,
                            DteModel.period == datetime.now().strftime('%Y-%m')
                        ).count()

                        branch_office_qty = self.db.query(BranchOfficeModel).filter(
                            BranchOfficeModel.dte_code == dte.get('sucursal_sii')
                        ).count()

                        if validate_dte_existence == 0 and branch_office_qty > 0:
                            store_dte = DteModel(
                                branch_office_id=branch_office.id,
                                cashier_id=0,
                                dte_type_id=dte_type_id,
                                dte_version_id=1,
                                status_id=4,
                                folio=dte.get('folio'),
                                rut=rut,
                                cash_amount=dte.get('total'),
                                card_amount=0,
                                subtotal=round(dte.get('total') / 1.19),
                                tax=dte.get('total') - round(dte.get('total') / 1.19),
                                discount=0,
                                total=dte.get('total'),
                                ticket_serial_number=0,
                                ticket_hour=0,
                                ticket_transaction_number=0,
                                ticket_dispenser_number=0,
                                ticket_number=0,
                                ticket_station_number=0,
                                ticket_sa=0,
                                ticket_correlative=0,
                                period = datetime.now().strftime('%Y-%m'),
                                entrance_hour='',
                                exit_hour='',
                                added_date=dte.get('fecha')
                            )

                            self.db.add(store_dte)
                        try:
                            self.db.commit()
                            print(f"DTE con folio {dte.get('folio')} guardado correctamente.")
                        except Exception as e:
                            print(f"Error al guardar el DTE con folio {dte.get('folio')}: {str(e)}")
                    else:
                        print(f"El DTE con folio {dte.get('folio')} ya existe en la base de datos.")
            except json.JSONDecodeError:
                print("La respuesta no es un JSON válido:")
                print(response.text)

    def get_total_quantity(user_inputs):

        if user_inputs['rol_id'] == 4 or user_inputs['rol_id'] == 5:
            user_inputs['rol_id'] = 1

        if user_inputs['rol_id'] == 3:
            user_inputs['rol_id'] = 4

        url = "https://jisparking.com/api/dte/receivable/"+ str(user_inputs['rol_id']) +"/"+ str(user_inputs['rut']) +"?api_token="+ str(user_inputs['api_token']) +""

        payload={}
        headers = {}

        response = requests.request("POST", url, headers=headers, data=payload)

        return response.text
    
    def get_total_amount(user_inputs):

        if user_inputs['rol_id'] == 4 or user_inputs['rol_id'] == 5:
            user_inputs['rol_id'] = 1

        if user_inputs['rol_id'] == 3:
            user_inputs['rol_id'] = 4
            
        url = "https://jisparking.com/api/dte/receivable/"+ str(user_inputs['rol_id']) +"/"+ str(user_inputs['rut']) +"?api_token="+ str(user_inputs['api_token']) +""

        payload={}
        headers = {}

        response = requests.request("POST", url, headers=headers, data=payload)

        return response.text
    
    def store(self, dte_inputs):
        dte_count = self.db.query(DteModel).filter(DteModel.folio == dte_inputs['folio']).count()

        if dte_count == 0:
            dte = DteModel(
                branch_office_id=dte_inputs['branch_office_id'],
                cashier_id=dte_inputs['cashier_id'],
                dte_type_id=dte_inputs['dte_type_id'],
                folio=dte_inputs['folio'],
                rut='66666666-6',
                cash_amount=dte_inputs['cash_amount'],
                card_amount=dte_inputs['card_amount'],
                subtotal=dte_inputs['subtotal'],
                tax=dte_inputs['tax'],
                discount=dte_inputs['discount'],
                total=dte_inputs['total'],
                ticket_serial_number=dte_inputs['ticket_serial_number'],
                ticket_hour=dte_inputs['ticket_hour'],
                ticket_transaction_number=dte_inputs['ticket_transaction_number'],
                ticket_dispenser_number=dte_inputs['ticket_dispenser_number'],
                ticket_number=dte_inputs['ticket_number'],
                ticket_station_number=dte_inputs['ticket_station_number'],
                ticket_sa=dte_inputs['ticket_sa'],
                ticket_correlative=dte_inputs['ticket_correlative'],
                entrance_hour=dte_inputs['entrance_hour'],
                exit_hour=dte_inputs['exit_hour'],
                added_date=dte_inputs['added_date']
            )

            self.db.add(dte)

            try:
                self.db.commit()
                return 1
            except Exception as e:
                error_message = str(e)
                return f"Error: {error_message}"
        else:
            return 2
        
    def existence(self, folio):
        # Filtra todos los registros que coincidan con los criterios especificados
        check_existence = self.db.query(DteModel)\
                            .filter(DteModel.folio == folio)\
                            .count()
        
        if check_existence > 0:
            return 1
        else:
            return 0

    def validate_quantity_tickets(self, total_machine_ticket, branch_office_id, cashier_id, added_date):
        # Convertir string a date
        added_date_obj = datetime.strptime(added_date, "%Y-%m-%d").date()

        start_date = datetime.combine(added_date_obj, datetime.min.time())
        end_date = start_date + timedelta(days=1)

        quantity = self.db.query(DteModel)\
            .filter(DteModel.branch_office_id == branch_office_id)\
            .filter(DteModel.cashier_id == cashier_id)\
            .filter(DteModel.added_date >= start_date)\
            .filter(DteModel.added_date < end_date)\
            .count()

        return 1 if quantity == total_machine_ticket else 0

        
    def verifiy_credit_note_amount(self, branch_office_id, cashier_id, added_date):
        amount = self.db.query(func.sum(DteModel.cash_amount))\
            .filter(DteModel.branch_office_id == branch_office_id)\
            .filter(DteModel.cashier_id == cashier_id)\
            .filter(DteModel.status_id == 5)\
            .filter(cast(DteModel.added_date, Date) == added_date)\
            .scalar()

        return amount or 0  # Retorna 0 si amount es None

    def delete(self, folio, branch_office_id, cashier_id, added_date, single):
        if single == 1:
            try:
                # Filtra todos los registros que coincidan con los criterios especificados
                data = self.db.query(DteModel)\
                            .filter(DteModel.branch_office_id == branch_office_id)\
                            .filter(DteModel.cashier_id == cashier_id)\
                            .filter(cast(DteModel.added_date, Date) == added_date)\
                            .filter(DteModel.folio == folio)\
                            .first()

                if data:
                    self.db.delete(data)
                    self.db.commit()
                    return 1
                else:
                    return "No data found"
            except Exception as e:
                error_message = str(e)
                return f"Error: {error_message}"
        else:
            try:
                # Filtra todos los registros que coincidan con los criterios especificados
                data = self.db.query(DteModel)\
                            .filter(DteModel.branch_office_id == branch_office_id)\
                            .filter(DteModel.cashier_id == cashier_id)\
                            .filter(cast(DteModel.added_date, Date) == added_date)\
                            .all()

                if data:
                    # Elimina todos los registros encontrados
                    for record in data:
                        self.db.delete(record)
                    self.db.commit()
                    return 1
                else:
                    return "No data found"
            except Exception as e:
                error_message = str(e)
                return f"Error: {error_message}"
            
    def _subscriber_nc_denied_folio_keys(self, dte_rows) -> set:
        """Folios (33/39) que ya tienen NC tipo 61 — una sola consulta para todo el lote."""
        folio_keys = set()
        for dte in dte_rows:
            folio = getattr(dte, "folio", None)
            try:
                folio_int = int(folio) if folio not in (None, "", 0) else 0
            except (TypeError, ValueError):
                folio_int = 0
            if folio_int > 0:
                folio_keys.add(str(folio_int))
                folio_keys.add(str(folio).strip())
        if not folio_keys:
            return set()

        denied = (
            self.db.query(DteModel.denied_folio)
            .filter(DteModel.dte_type_id == 61)
            .filter(DteModel.denied_folio.in_(folio_keys))
            .all()
        )
        return {str(row[0]).strip() for row in denied if row[0] not in (None, "")}

    def _subscriber_dte_has_credit_note(self, dte, nc_denied_folios=None) -> bool:
        """
        True si el DTE (33/39) ya fue anulado con NC.
        La NC (tipo 61) guarda el folio anulado en `denied_folio`.
        """
        folio = getattr(dte, "folio", None)
        try:
            folio_int = int(folio) if folio not in (None, "", 0) else 0
        except (TypeError, ValueError):
            folio_int = 0
        if folio_int > 0:
            folio_keys = {str(folio_int), str(folio).strip()}
            if nc_denied_folios is not None:
                if folio_keys & nc_denied_folios:
                    return True
            else:
                nc_exists = (
                    self.db.query(DteModel.id)
                    .filter(DteModel.dte_type_id == 61)
                    .filter(DteModel.denied_folio.in_(folio_keys))
                    .first()
                )
                if nc_exists:
                    return True

        comment = (getattr(dte, "comment", None) or "").casefold()
        return "nota de crédito" in comment or "nota de credito" in comment

    def _index_pxq_items_by_dte_id(self, dte_ids):
        if not dte_ids:
            return {}
        rows = (
            self.db.query(CustomerDteItemModel)
            .filter(CustomerDteItemModel.dte_id.in_(dte_ids))
            .order_by(
                CustomerDteItemModel.dte_id.asc(),
                CustomerDteItemModel.line_number.asc(),
                CustomerDteItemModel.id.asc(),
            )
            .all()
        )
        grouped = defaultdict(list)
        for row in rows:
            grouped[row.dte_id].append(row)
        return grouped

    def _index_dte_references_by_dte_id(self, dte_ids):
        if not dte_ids:
            return {}
        rows = (
            self.db.query(DteReferenceModel)
            .filter(DteReferenceModel.dte_id.in_(dte_ids))
            .order_by(DteReferenceModel.dte_id.asc(), DteReferenceModel.id.asc())
            .all()
        )
        grouped = defaultdict(list)
        for row in rows:
            grouped[row.dte_id].append(row)
        return grouped

    def _copy_period_open_dte_references(self, source_dte_id, target_dte_id, cached_refs=None):
        """Copia todas las filas de dte_references del periodo anterior."""
        source_refs = cached_refs
        if source_refs is None:
            source_refs = (
                self.db.query(DteReferenceModel)
                .filter(DteReferenceModel.dte_id == source_dte_id)
                .order_by(DteReferenceModel.id.asc())
                .all()
            )
        now = datetime.now()
        for ref in source_refs:
            self.db.add(
                DteReferenceModel(
                    dte_id=target_dte_id,
                    reference_type_id=ref.reference_type_id,
                    reference_date_id=ref.reference_date_id,
                    reference_code=ref.reference_code,
                    reference_description=ref.reference_description,
                    added_date=now,
                )
            )

    def _load_period_open_pxq_items(self, source_dte, period_detail, pxq_items_by_dte=None):
        """Líneas PXQ del periodo anterior; si no hay en BD, reconstruye desde el encabezado dtes."""
        if pxq_items_by_dte is not None:
            rows = pxq_items_by_dte.get(source_dte.id, [])
        else:
            rows = (
                self.db.query(CustomerDteItemModel)
                .filter(CustomerDteItemModel.dte_id == source_dte.id)
                .order_by(
                    CustomerDteItemModel.line_number.asc(),
                    CustomerDteItemModel.id.asc(),
                )
                .all()
            )
        if rows:
            return rows
        return self._synthesize_legacy_pxq_items(source_dte, period_detail)

    @staticmethod
    def _safe_dte_amount(value) -> int:
        if value is None or value == "":
            return 0
        try:
            return int(round(float(value)))
        except (TypeError, ValueError):
            return 0

    @staticmethod
    def _period_open_category_id(source_dte) -> int:
        """Copia category_id del periodo anterior sin inferir (1→1, 2→2, 3→3)."""
        return int(source_dte.category_id) if source_dte.category_id is not None else 1

    @staticmethod
    def _pxq_open_line_detail(period_detail: str, item_name) -> str:
        """Detalle PXQ del nuevo periodo, p.ej. 'Julio 2026' (mismo criterio que create/edit)."""
        label = (period_detail or "").strip()
        if label:
            return label
        name = (item_name or "").strip()
        return name or "-"

    @staticmethod
    def _period_open_net_total_from_dte(source_dte) -> int:
        """Neto del encabezado dtes cuando no hay customer_dte_items (legacy)."""
        for attr in ("subtotal", "payment_amount"):
            net = DteClass._safe_dte_amount(getattr(source_dte, attr, None))
            if net > 0:
                return net
        for attr in ("cash_amount", "total"):
            gross = DteClass._safe_dte_amount(getattr(source_dte, attr, None))
            if gross > 0:
                return round(gross / 1.19)
        return 0

    def _synthesize_legacy_pxq_items(self, source_dte, period_detail):
        """
        DTEs cat. 2/3 sin filas en customer_dte_items: reconstruye línea(s) PXQ desde dtes.
        El detalle queda con el mes del periodo que se apertura (p.ej. Julio 2026).
        """
        net_total = self._period_open_net_total_from_dte(source_dte)
        if net_total <= 0:
            return []

        qty_raw = getattr(source_dte, "quantity", None)
        try:
            qty = int(qty_raw) if qty_raw not in (None, "", 0) else 1
        except (TypeError, ValueError):
            qty = 1
        qty = max(1, qty)

        if qty == 1:
            unit_amount = net_total
            total_amount = net_total
        else:
            unit_amount = max(1, round(net_total / qty))
            total_amount = unit_amount * qty

        line_detail = self._pxq_open_line_detail(period_detail, None)
        return [
            SimpleNamespace(
                line_number=1,
                quantity=qty,
                unit_amount=unit_amount,
                total_amount=total_amount,
                description=line_detail,
                item_code=None,
                item_name="Estacionamiento",
                unit_measure="UN",
                discount_amount=0,
                dsc_item=line_detail,
                status_id=1,
            )
        ]

    def _persist_period_open_pxq_items(self, target_dte_id, source_items, period_detail):
        detail_label = (period_detail or "").strip() or "-"
        now = datetime.now()
        for row in source_items:
            item_name = (getattr(row, "item_name", None) or "").strip()
            if not item_name:
                item_name = "Estacionamiento"
            self.db.add(
                CustomerDteItemModel(
                    dte_id=target_dte_id,
                    line_number=row.line_number,
                    quantity=row.quantity,
                    unit_amount=row.unit_amount,
                    total_amount=row.total_amount,
                    description=detail_label,
                    item_code=row.item_code,
                    item_name=item_name,
                    unit_measure=row.unit_measure or "UN",
                    discount_amount=row.discount_amount or 0,
                    dsc_item=detail_label,
                    status_id=row.status_id or 1,
                    added_date=now,
                    updated_date=now,
                )
            )

    def _period_open_header_amounts(self, source_dte, source_item_rows):
        """
        Montos del borrador del nuevo periodo: subtotal (neto), tax (IVA), total/cash_amount (bruto).
        Prioriza la suma neta de líneas PXQ; si no hay líneas, copia el encabezado del periodo anterior.
        Si el origen tiene chip_id=1, se restan $5.000 (el mes nuevo no hereda el cobro del chip).
        """
        from app.backend.classes.customer_ticket_class import DTE_CHIP_AMOUNT_CLP

        if source_item_rows:
            item_dicts = [{"total_amount": row.total_amount} for row in source_item_rows]
            pxq_net = pxq_net_total_from_items(item_dicts)
            if pxq_net is not None:
                subtotal, tax, total, cash = dte_totals_from_net(pxq_net)
                return int(cash), int(subtotal), int(tax), int(total)

        cash = int(source_dte.cash_amount or 0)
        card = int(source_dte.card_amount or 0)
        total = int(source_dte.total or 0)
        subtotal = int(source_dte.subtotal or 0)
        tax = int(source_dte.tax or 0)

        chip = int(getattr(source_dte, "chip_id", 0) or 0)
        category = int(getattr(source_dte, "category_id", 1) or 1)
        if chip == 1 and category != 3:
            # Bruto con chip (cash, card o total) → quitar chip para el nuevo periodo
            if card > 0 and cash == 0:
                gross = card
            elif cash > 0:
                gross = cash
            else:
                gross = total
            gross = max(0, int(gross) - int(DTE_CHIP_AMOUNT_CLP))
            subtotal = round(gross / 1.19)
            tax = gross - subtotal
            cash = gross
            total = gross

        return cash, subtotal, tax, total

    def open_customer_billing_period(self, period):
        current_period = HelperClass.fix_current_dte_period(period)
        last_period = HelperClass.fix_last_dte_period(period)

        try:
            # Solo emitidas (v1). Incluir v2 (recibidas de proveedores) clonaba
            # facturas de compra con folio=0 en received_tributary_documents.
            dte_data = (
                self.db.query(DteModel)
                .filter(DteModel.period == last_period)
                .filter(DteModel.status_id.in_([4, 5]))
                .filter(DteModel.dte_version_id == 1)
                .filter(DteModel.dte_type_id.in_([33, 39]))
                .filter(DteModel.cashier_id == 0)
                .all()
            )

            if not dte_data:
                return "No data found"

            nc_denied_folios = self._subscriber_nc_denied_folio_keys(dte_data)
            dte_data = [
                d
                for d in dte_data
                if not self._subscriber_dte_has_credit_note(d, nc_denied_folios)
            ]

            if not dte_data:
                return "No data found"

            period_detail = HelperClass.period_detail_label(current_period)
            source_ids = [d.id for d in dte_data]
            pxq_items_by_dte = self._index_pxq_items_by_dte_id(source_ids)

            stats = {
                "created": 0,
                "normal": 0,
                "pxq_lines": 0,
                "pxq_no_lines": 0,
                "item_rows": 0,
            }

            for dte_datum in dte_data:
                added_date = HelperClass.create_period_date(period)
                target_category = self._period_open_category_id(dte_datum)
                uses_pxq = target_category in (2, 3)

                source_items = []
                pxq_quantity = None
                if uses_pxq:
                    source_items = self._load_period_open_pxq_items(
                        dte_datum, period_detail, pxq_items_by_dte=pxq_items_by_dte
                    )
                    if source_items:
                        pxq_quantity = sum(int(row.quantity or 0) for row in source_items)
                        stats["pxq_lines"] += 1
                    else:
                        stats["pxq_no_lines"] += 1
                        if target_category == 3 and dte_datum.quantity:
                            pxq_quantity = dte_datum.quantity
                else:
                    stats["normal"] += 1

                cash_amount, subtotal, tax, total = self._period_open_header_amounts(
                    dte_datum, source_items if uses_pxq else []
                )
                # El mes nuevo no hereda chip: montos ya vienen sin los $5.000 (ver _period_open_header_amounts).
                chip_id = 0

                dte = DteModel(
                    rut=dte_datum.rut,
                    branch_office_id=dte_datum.branch_office_id,
                    cashier_id=0,
                    dte_type_id=dte_datum.dte_type_id,
                    dte_version_id=1,
                    expense_type_id=25,
                    chip_id=chip_id,
                    status_id=1,
                    folio=0,
                    cash_amount=cash_amount,
                    card_amount=0,
                    subtotal=subtotal,
                    tax=tax,
                    discount=0,
                    total=total,
                    period=current_period,
                    category_id=target_category,
                    payment_term_id=int(getattr(dte_datum, "payment_term_id", None) or 1),
                    quantity=pxq_quantity if uses_pxq else None,
                    added_date=added_date,
                )

                self.db.add(dte)
                self.db.flush()
                stats["created"] += 1

                if uses_pxq and source_items:
                    self._persist_period_open_pxq_items(dte.id, source_items, period_detail)
                    stats["item_rows"] += len(source_items)

                # category_id 2 se conserva pero sin filas en dte_references: referencias vacías para el nuevo mes.

            self.db.commit()
            return (
                "Opened period successfully"
                f"|created={stats['created']}"
                f"|pxq_lines={stats['pxq_lines']}"
                f"|pxq_no_lines={stats['pxq_no_lines']}"
                f"|item_rows={stats['item_rows']}"
                f"|normal={stats['normal']}"
            )
        except Exception as e:
            self.db.rollback()
            return f"Error: {str(e)}"

    def resend(self, dte_id, email):
        dte = self.db.query(DteModel).filter(DteModel.id == dte_id).first()
        if not dte:
            return {"status": "error", "message": "DTE no encontrado"}

        if not dte.folio:
            return {"status": "error", "message": "DTE sin folio para reenvío por correo"}

        from app.backend.classes.dte_subscriber_email_class import (
            DteSubscriberEmailClass,
            is_subscriber_v2_dte,
        )

        if is_subscriber_v2_dte(self.db, dte):
            print(
                f"[resend] DTE v2 correo HTML folio={dte.folio} tipo={dte.dte_type_id} to={email}",
                flush=True,
            )
            customer = (
                self.db.query(CustomerModel)
                .filter(CustomerModel.rut == dte.rut)
                .first()
            )
            return DteSubscriberEmailClass(self.db).send(dte, customer=customer, to_emails=email)

        # Factura LibreDTE (sin cambios)
        url = (
            "https://libredte.cl/api/dte/dte_emitidos/enviar_email/"
            + str(dte.dte_type_id)
            + "/"
            + str(dte.folio)
            + "/76063822"
        )

        token = "JXou3uyrc7sNnP2ewOCX38tWZ6BTm4D1"

        payload = json.dumps({
            "emails": email,
            "asunto": None,
            "mensaje": None,
            "pdf": True,
            "cedible": False,
            "papelContinuo": 0
        })

        headers = {
            'Accept': 'application/json',
            'Authorization': f'Bearer {token}'
        }

        response = requests.request("POST", url, headers=headers, data=payload, timeout=45)

        print(response.text, flush=True)

        if response.status_code == 200:
            return {"status": "success", "message": "Correo LibreDTE enviado"}

        return {
            "status": "error",
            "message": f"LibreDTE correo HTTP {response.status_code}: {(response.text or '')[:300]}",
        }
    def get_massive_codes(self):
        period = datetime.now().strftime('%Y-%m')

        dte_data = (
            self.db.query(DteModel)
            .filter(DteModel.status_id == 5)
            .filter(DteModel.payment_type_id == 2)
            .filter(DteModel.dte_version_id == 1)
            .filter(DteModel.period == period)
            .filter(DteModel.comment.is_(None))
            .all()
        )

        token = "JXou3uyrc7sNnP2ewOCX38tWZ6BTm4D1"
        search_url = "https://libredte.cl/api/pagos/cobros/buscar/76063822"
        base_info_url = "https://libredte.cl/api/pagos/cobros/info"
        
        headers = {
            'Accept': 'application/json',
            'Authorization': f'Bearer {token}'
        }

        for dte in dte_data:
            print("Folio:", dte.folio)

            payload = {
                "codigo": None,
                "vencidos": None,
                "vencen_hoy": None,
                "vigentes": None,
                "sin_vencimiento": None,
                "dte_emitidos": None,
                "receptor": None,
                "dte": None,
                "folio": dte.folio,
                "fecha_desde": None,
                "fecha_hasta": None,
                "pagado": None,
                "pagado_desde": None,
                "pagado_hasta": None,
                "total": None,
                "total_desde": None,
                "total_hasta": None,
                "medio": None,
                "sucursal": None
            }

            try:
                # 1. Obtener código
                response = requests.post(search_url, headers=headers, json=payload)
                response.raise_for_status()
                data = response.json()

                if data:
                    codigo = data[0].get("codigo")
                    print("Código extraído:", codigo)

                    # 2. Obtener info detallada
                    rut_emisor = "76063822-6"
                    info_url = f"{base_info_url}/{codigo}/{rut_emisor}?getDocumento=0&getDetalle=0&getLinks=0"

                    info_headers = {
                        'Accept': 'application/json',
                        'Authorization': f'Bearer {token}'
                    }

                    info_response = requests.get(info_url, headers=info_headers)
                    info_response.raise_for_status()
                    info_data = info_response.json()

                    # 3. Extraer authorizationCode
                    authorization_code = (
                        info_data
                        .get("datos", {})
                        .get("detailOutput", {})
                        .get("authorizationCode")
                    )

                    print("Authorization Code:", authorization_code)

                    # 4. Guardar en la BD
                    dte_record = (
                        self.db.query(DteModel)
                        .filter(DteModel.folio == dte.folio)
                        .filter(DteModel.dte_version_id == 1)
                        .first()
                    )

                    dte_record.comment = f"Código de autorización: {authorization_code}"
                    self.db.commit()
                    self.db.refresh(dte_record)

                else:
                    print("No hay resultados para este folio")

            except Exception as e:
                print(f"Error al procesar folio {dte.folio}: {str(e)}")

        return "Listo"

    def get_dte_authorization_code(self, folio: int):
        token = "JXou3uyrc7sNnP2ewOCX38tWZ6BTm4D1"
        search_url = "https://libredte.cl/api/pagos/cobros/buscar/76063822"
        base_info_url = "https://libredte.cl/api/pagos/cobros/info"
        
        headers = {
            'Accept': 'application/json',
            'Authorization': f'Bearer {token}'
        }

        dte = (
            self.db.query(DteModel)
            .filter(DteModel.folio == folio)
            .filter(DteModel.dte_version_id == 1)
            .first()
        )

        if not dte:
            print(f"No se encontró el DTE con folio {folio}")
            return 2

        print("Folio:", dte.folio)

        payload = {
            "codigo": None,
            "vencidos": None,
            "vencen_hoy": None,
            "vigentes": None,
            "sin_vencimiento": None,
            "dte_emitidos": None,
            "receptor": None,
            "dte": None,
            "folio": dte.folio,
            "fecha_desde": None,
            "fecha_hasta": None,
            "pagado": None,
            "pagado_desde": None,
            "pagado_hasta": None,
            "total": None,
            "total_desde": None,
            "total_hasta": None,
            "medio": None,
            "sucursal": None
        }

        try:
            # 1. Obtener código
            response = requests.post(search_url, headers=headers, json=payload)
            response.raise_for_status()
            data = response.json()

            if data:
                codigo = data[0].get("codigo")
                print("Código extraído:", codigo)

                # 2. Obtener info detallada
                rut_emisor = "76063822-6"
                info_url = f"{base_info_url}/{codigo}/{rut_emisor}?getDocumento=0&getDetalle=0&getLinks=0"

                info_response = requests.get(info_url, headers=headers)
                info_response.raise_for_status()
                info_data = info_response.json()

                # 3. Extraer authorizationCode
                authorization_code = (
                    info_data
                    .get("datos", {})
                    .get("detailOutput", {})
                    .get("authorizationCode")
                )

                print("Authorization Code:", authorization_code)

                if authorization_code:
                    # 4. Guardar en la BD
                    dte.comment = f"Código de autorización: {authorization_code}"
                    self.db.commit()
                    self.db.refresh(dte)
                    return 1

            print("No se obtuvo código o authorizationCode")
            return 2

        except Exception as e:
            print(f"Error al procesar folio {dte.folio}: {str(e)}")
            return 2

    def total_dtes_to_be_sent(self, branch_office_id, dte_type_id, category_id=0):
        """
        Obtiene la cantidad total de DTEs que deben ser enviados contando directamente desde DteModel
        con filtros específicos: status_id=2 (o status_id=14 para dte_type_id=61), dte_version_id=1, período actual, branch_office_id y dte_type_id
        
        Parámetros:
        - branch_office_id: ID de la sucursal (si es 0, cuenta todas las sucursales)
        - dte_type_id: ID del tipo de DTE (si es 0, cuenta todos los tipos)
        - category_id: categoría DTE (1 normal, 2 referencias, 3 PXQ; 0 = todas)
        """
        try:
            # El período va dentro del filtro de status (NC admite meses anteriores)
            base_filter = [
                DteModel.dte_version_id == 1
            ]
            
            base_filter.append(self._massive_send_status_filter(dte_type_id))
            
            # Si branch_office_id no es 0, filtrar por sucursal específica
            if branch_office_id != 0:
                base_filter.append(DteModel.branch_office_id == branch_office_id)
            
            # Si dte_type_id es mayor que 0, filtrar por tipo de DTE
            if dte_type_id > 0:
                base_filter.append(DteModel.dte_type_id == dte_type_id)

            base_filter.append(self._massive_send_category_filter(category_id))
            
            quantity = self.db.query(DteModel).filter(*base_filter).count()
            
            return quantity
        except Exception as e:
            print(f"Error al obtener total DTEs to be sent: {str(e)}")
            return 0

    def decrease_dtes_to_be_sent(self):
        """
        Decrementa en 1 la cantidad total de DTEs que deben ser enviados en la tabla total_dtes_to_be_sent con id = 1
        """
        try:            
            total_record = self.db.query(TotalDtesToBeSentModel).filter(TotalDtesToBeSentModel.id == 1).first()
            if total_record and total_record.quantity > 0:
                total_record.quantity -= 1
                self.db.commit()
                print(f"✅ DTEs restantes por enviar: {total_record.quantity}")
                return total_record.quantity
            else:
                print("⚠️ No hay DTEs pendientes para decrementar")
                return 0
        except Exception as e:
            self.db.rollback()
            print(f"⚠️ Error al decrementar contador (tabla no actualizable): {str(e)}")
            print("ℹ️ El DTE se procesó correctamente, solo falló el contador")
            return 0

    def send_massive_dtes(self):
        """
        Envía WhatsApp masivamente para DTEs del período actual con status_id = 2
        """
        try:
            # Obtener el período actual en formato YYYY-MM
            current_period = datetime.now().strftime('%Y-%m')
            
            # Solo categoría estándar (1) o grupal (3); excluye referencias (2)
            dtes = self.db.query(DteModel).filter(
                DteModel.period == current_period,
                DteModel.status_id == 2,
                DteModel.branch_office_id == 32,
                self._massive_send_category_filter(),
            ).all()
            
            whatsapp_class = WhatsappClass(self.db)
            successful_sends = 0
            failed_sends = 0
            results = []
            
            print(f"Enviando WhatsApp masivo para {len(dtes)} DTEs del período {current_period}")
            
            for dte in dtes:
                whatsapp_response = None
                customer_name = "No disponible"
                customer_phone = "No disponible"
                
                try:
                    # Obtener datos del cliente para todos los casos (siempre necesario para el response)
                    
                    customer = CustomerClass(self.db).get_by_rut(dte.rut)
                    customer_data = json.loads(customer)
                    
                    # Extraer nombre y teléfono del cliente
                    if customer_data and 'customer_data' in customer_data:
                        customer_name = customer_data['customer_data'].get('customer', 'No disponible')
                        customer_phone = customer_data['customer_data'].get('phone', 'No disponible')
                    
                    # Aplicar el mismo proceso que en generate_ticket/generate_bill según el tipo
                    # Si el DTE no tiene folio, necesita generarlo primero
                    if not dte.folio or dte.folio == 0:
                        self._prepare_massive_emit_category(dte)
                        # Crear un objeto form_data simulado
                        form_data_sim = FormDataSimulator(dte, massive_emit=True)
                        
                        # Verificar el tipo de DTE para usar la clase correcta
                        if dte.dte_type_id == 39:  # Boleta electrónica (emisión v2)
                            customer_ticket_class = CustomerTicketClass(self.db)
                            result = customer_ticket_class.generate_v2(form_data_sim)
                            if result.get("status") != "success":
                                raise Exception(result.get("message") or "Error emitir boleta v2")
                            self.db.refresh(dte)
                            whatsapp = result.get("whatsapp") or {}
                            whatsapp_response = self._resolve_massive_whatsapp(
                                dte,
                                whatsapp_class,
                                {
                                    "whatsapp_sent": whatsapp.get("status") != "deferred",
                                    "whatsapp_result": whatsapp,
                                    "email": result.get("email"),
                                },
                            )
                                
                        elif dte.dte_type_id == 33:  # Factura electrónica (emisión v2)
                            customer_bill_class = CustomerBillClass(self.db)
                            result = customer_bill_class.generate_v2(form_data_sim)
                            if result.get("status") != "success":
                                raise Exception(result.get("message") or "Error emitir factura v2")
                            self.db.refresh(dte)
                            whatsapp = result.get("whatsapp") or {}
                            whatsapp_response = self._resolve_massive_whatsapp(
                                dte,
                                whatsapp_class,
                                {
                                    "whatsapp_sent": whatsapp.get("status") != "deferred",
                                    "whatsapp_result": whatsapp,
                                    "email": result.get("email"),
                                },
                            )
                        else:
                            raise Exception(f"Tipo de DTE no soportado: {dte.dte_type_id}")
                            
                    else:
                        self._pin_massive_standard_category(dte)
                        # Si ya tiene folio, solo actualizar status y enviar WhatsApp
                        dte.status_id = 4
                        self.db.commit()
                        # Enviar WhatsApp y capturar respuesta
                        whatsapp_response = whatsapp_class.send(dte, dte.rut)
                    
                    # Verificar si WhatsApp fue exitoso
                    if self._whatsapp_v2_accepted(whatsapp_response):
                        successful_sends += 1
                        
                        # Decrementar contador de DTEs pendientes
                        remaining_dtes = self.decrease_dtes_to_be_sent()
                        
                        results.append({
                            "id": dte.id,
                            "folio": dte.folio,
                            "rut": dte.rut,
                            "customer_name": customer_name,
                            "customer_phone": customer_phone,
                            "dte_type_id": dte.dte_type_id,
                            "status": "success",
                            "message": "DTE processed and WhatsApp sent successfully",
                            "whatsapp_response": whatsapp_response,
                            "remaining_dtes": remaining_dtes
                        })
                        
                        print(f"✅ DTE procesado y WhatsApp enviado para ID: {dte.id}, Folio: {dte.folio}, Tipo: {dte.dte_type_id}")
                    else:
                        # WhatsApp falló pero DTE se procesó
                        failed_sends += 1
                        
                        # Decrementar contador de DTEs pendientes (DTE se procesó aunque WhatsApp falló)
                        remaining_dtes = self.decrease_dtes_to_be_sent()
                        
                        results.append({
                            "id": dte.id,
                            "folio": dte.folio,
                            "rut": dte.rut,
                            "customer_name": customer_name,
                            "customer_phone": customer_phone,
                            "dte_type_id": dte.dte_type_id,
                            "status": "partial_success",
                            "message": "DTE processed but WhatsApp failed",
                            "whatsapp_response": whatsapp_response,
                            "remaining_dtes": remaining_dtes
                        })
                        
                        print(f"⚠️ DTE procesado pero WhatsApp falló para ID: {dte.id}, Folio: {dte.folio}, Tipo: {dte.dte_type_id}")
                    
                except Exception as e:
                    # Capturar cualquier error y continuar con el siguiente DTE
                    failed_sends += 1
                    
                    # Verificar si es un error de duplicado - NO ENVIAR WhatsApp
                    if "duplicado" in str(e).lower():
                        results.append({
                            "id": dte.id,
                            "folio": dte.folio if hasattr(dte, 'folio') else None,
                            "rut": dte.rut,
                            "customer_name": customer_name,
                            "customer_phone": customer_phone,
                            "dte_type_id": dte.dte_type_id,
                            "status": "duplicate_error",
                            "message": f"DTE duplicado detectado - No se envió WhatsApp: {str(e)}",
                            "whatsapp_response": None
                        })
                        
                        print(f"🚫 DTE duplicado detectado para ID: {dte.id}, RUT: {dte.rut}, Tipo: {dte.dte_type_id}: {str(e)}")
                    else:
                        # Otros errores
                        results.append({
                            "id": dte.id,
                            "folio": dte.folio if hasattr(dte, 'folio') else None,
                            "rut": dte.rut,
                            "customer_name": customer_name,
                            "customer_phone": customer_phone,
                            "dte_type_id": dte.dte_type_id,
                            "status": "error",
                            "message": f"Error processing DTE: {str(e)}",
                            "whatsapp_response": whatsapp_response
                        })
                        
                        print(f"❌ Error procesando DTE ID: {dte.id}, RUT: {dte.rut}, Tipo: {dte.dte_type_id}: {str(e)}")
                    
                    # Continuar con el siguiente DTE sin detener el foreach
                    continue
            
            return {
                "status": "success",
                "period": current_period,
                "total_dtes": len(dtes),
                "successful_sends": successful_sends,
                "failed_sends": failed_sends,
                "message": f"Envío masivo completado para período {current_period}. {successful_sends} exitosos, {failed_sends} fallidos.",
                "results": results
            }
            
        except Exception as e:
            print(f"Error en envío masivo de WhatsApp: {str(e)}")
            return {
                "status": "error",
                "message": f"Error en envío masivo: {str(e)}"
            }

    def _massive_resend_whatsapp_query(
        self,
        period: str | None = None,
        *,
        all_periods: bool = False,
        force: bool = False,
        dte_type_id: int | None = None,
    ):
        target_period = (period or datetime.now().strftime("%Y-%m")).strip()
        # dte_type_id=33 facturas, 39 boletas; None = ambos
        type_ids = [33, 39]
        if dte_type_id is not None:
            tid = int(dte_type_id)
            if tid not in (33, 39):
                raise ValueError("dte_type_id debe ser 33 (factura) o 39 (boleta)")
            type_ids = [tid]
        query = self.db.query(DteModel).filter(
            DteModel.dte_type_id.in_(type_ids),
            DteModel.status_id == 4,
        )
        if not all_periods:
            query = query.filter(DteModel.period == target_period)
        if not force:
            query = query.filter(
                or_(
                    DteModel.massive_resend_status_id != 1,
                    DteModel.massive_resend_status_id.is_(None),
                )
            )
        return query.order_by(DteModel.id.asc()), target_period

    @staticmethod
    def _customer_contact(customer) -> tuple[str, str]:
        if not customer:
            return "No disponible", "No disponible"
        name = (getattr(customer, "customer", None) or "").strip() or "No disponible"
        phone = (getattr(customer, "phone", None) or "").strip() or "No disponible"
        return name, phone

    def _massive_resend_whatsapp_send_dte(self, dte, whatsapp_class=None) -> dict:
        """Envía WhatsApp + correo de un DTE; massive_resend_status_id=1 si Meta acepta WhatsApp."""
        whatsapp_class = whatsapp_class or WhatsappClass(self.db)
        customer_name, customer_phone = "No disponible", "No disponible"
        customer_email = ""

        if not dte.folio:
            return {
                "dte_id": dte.id,
                "folio": dte.folio,
                "dte_type_id": dte.dte_type_id,
                "rut": dte.rut,
                "customer_name": customer_name,
                "customer_phone": customer_phone,
                "customer_email": customer_email,
                "status": "skipped",
                "message": "DTE sin folio",
                "massive_resend_updated": False,
                "whatsapp_status": "skipped",
                "email_status": "skipped",
            }

        customer = self.db.query(CustomerModel).filter(CustomerModel.rut == dte.rut).first()
        customer_name, customer_phone = self._customer_contact(customer)
        if customer and getattr(customer, "email", None):
            customer_email = str(customer.email).strip()

        whatsapp_status = "failed"
        whatsapp_response = None
        whatsapp_message = "Error al reenviar WhatsApp"
        massive_updated = False

        try:
            whatsapp_response = whatsapp_class.send(dte, dte.rut)
            if whatsapp_response and whatsapp_response.get("whatsapp_accepted") == "accepted":
                dte.massive_resend_status_id = 1
                self.db.commit()
                self.db.refresh(dte)
                whatsapp_status = "success"
                whatsapp_message = "WhatsApp enviado"
                massive_updated = True
                print(
                    f"✅ WhatsApp reenviado DTE ID: {dte.id}, Folio: {dte.folio}, "
                    f"Cliente: {customer_name}",
                    flush=True,
                )
            else:
                if isinstance(whatsapp_response, dict):
                    whatsapp_message = whatsapp_response.get("message") or whatsapp_message
                print(
                    f"❌ WhatsApp falló DTE ID: {dte.id}, Folio: {dte.folio}, "
                    f"Cliente: {customer_name}: {whatsapp_message}",
                    flush=True,
                )
        except Exception as exc:
            whatsapp_status = "error"
            whatsapp_message = str(exc)
            print(
                f"❌ Excepción WhatsApp DTE ID: {dte.id}, Folio: {dte.folio}: {whatsapp_message}",
                flush=True,
            )

        email_status = "skipped"
        email_message = "Sin correo destinatario"
        email_response = None
        if customer_email:
            try:
                email_response = self.resend(dte.id, customer_email)
                if isinstance(email_response, dict):
                    email_status = email_response.get("status") or "error"
                    email_message = email_response.get("message") or str(email_response)
                elif email_response is None:
                    email_status = "success"
                    email_message = "Correo: envío solicitado"
                else:
                    email_status = "success"
                    email_message = str(email_response)
                print(
                    f"{'✅' if email_status == 'success' else '⚠️'} Correo DTE ID: {dte.id}, "
                    f"Folio: {dte.folio}, to={customer_email}: {email_message}",
                    flush=True,
                )
            except Exception as exc:
                email_status = "error"
                email_message = str(exc)
                print(
                    f"❌ Excepción correo DTE ID: {dte.id}, Folio: {dte.folio}: {email_message}",
                    flush=True,
                )

        parts = [whatsapp_message]
        if email_status == "success":
            parts.append("Correo enviado")
        elif email_status == "skipped":
            parts.append(f"Correo omitido ({email_message})")
        else:
            parts.append(f"Correo falló ({email_message})")

        overall = "success" if whatsapp_status == "success" else whatsapp_status
        return {
            "dte_id": dte.id,
            "folio": dte.folio,
            "dte_type_id": dte.dte_type_id,
            "rut": dte.rut,
            "customer_name": customer_name,
            "customer_phone": customer_phone,
            "customer_email": customer_email,
            "status": overall,
            "message": ". ".join(parts),
            "massive_resend_updated": massive_updated,
            "whatsapp_status": whatsapp_status,
            "whatsapp_response": whatsapp_response,
            "email_status": email_status,
            "email_message": email_message,
            "email_response": email_response,
        }

    def massive_resend_whatsapp_pending(
        self,
        period: str | None = None,
        *,
        all_periods: bool = False,
        force: bool = False,
        dte_type_id: int | None = None,
    ):
        query, target_period = self._massive_resend_whatsapp_query(
            period, all_periods=all_periods, force=force, dte_type_id=dte_type_id
        )
        dtes = query.all()
        items = []
        for dte in dtes:
            customer = self.db.query(CustomerModel).filter(CustomerModel.rut == dte.rut).first()
            customer_name, customer_phone = self._customer_contact(customer)
            items.append(
                {
                    "dte_id": dte.id,
                    "folio": dte.folio,
                    "dte_type_id": dte.dte_type_id,
                    "rut": dte.rut,
                    "customer_name": customer_name,
                    "customer_phone": customer_phone,
                    "customer_email": (getattr(customer, "email", None) or "").strip() if customer else "",
                    "period": dte.period,
                }
            )
        return {
            "status": "success",
            "period": None if all_periods else target_period,
            "all_periods": all_periods,
            "force": force,
            "dte_type_id": dte_type_id,
            "total": len(items),
            "dtes": items,
        }

    def massive_resend_whatsapp_send_one(self, dte_id: int) -> dict:
        dte = self.db.query(DteModel).filter(DteModel.id == dte_id).first()
        if not dte:
            return {"status": "error", "message": "DTE no encontrado"}
        if int(dte.dte_type_id or 0) not in (33, 39):
            return {"status": "error", "message": "Solo facturas (33) o boletas (39)"}
        if int(dte.status_id or 0) != 4:
            return {"status": "error", "message": "DTE no está en status 4 (por pagar)"}
        result = self._massive_resend_whatsapp_send_dte(dte)
        return {"status": "success", **result}

    def massive_resend_whatsapp(
        self,
        period: str | None = None,
        *,
        all_periods: bool = False,
        force: bool = False,
        dte_type_id: int | None = None,
    ):
        """
        Reenvía WhatsApp masivamente para DTEs status_id=4 (facturas 33 y/ o boletas 39).
        Actualiza massive_resend_status_id=1 solo cuando Meta acepta el envío.

        period: YYYY-MM (default mes actual). Ignorado si all_periods=True.
        all_periods: incluir todos los periodos con status 4.
        force: reenviar aunque massive_resend_status_id=1.
        dte_type_id: 33 solo facturas, 39 solo boletas; None = ambos.
        """
        try:
            query, target_period = self._massive_resend_whatsapp_query(
                period, all_periods=all_periods, force=force, dte_type_id=dte_type_id
            )
            dtes = query.all()

            whatsapp_class = WhatsappClass(self.db)
            successful_sends = 0
            failed_sends = 0
            results = []

            scope = "todos los periodos" if all_periods else f"periodo {target_period}"
            type_scope = {33: "facturas", 39: "boletas"}.get(dte_type_id, "facturas+boletas")
            print(
                f"Reenviando WhatsApp masivo ({scope}, {type_scope}, force={force}) "
                f"para {len(dtes)} DTEs status_id=4",
                flush=True,
            )

            for dte in dtes:
                item = self._massive_resend_whatsapp_send_dte(dte, whatsapp_class)
                results.append(item)
                if item.get("status") == "success":
                    successful_sends += 1
                else:
                    failed_sends += 1
            
            return {
                "status": "success",
                "period": None if all_periods else target_period,
                "all_periods": all_periods,
                "force": force,
                "dte_type_id": dte_type_id,
                "total_dtes": len(dtes),
                "successful_sends": successful_sends,
                "failed_sends": failed_sends,
                "results": results,
            }
            
        except Exception as e:
            print(f"Error en reenvío masivo de WhatsApp: {str(e)}")
            return {
                "status": "error",
                "message": f"Error en reenvío masivo: {str(e)}"
            }

    def _generate_complete_dte_by_id(self, dte_id: int):
        """Emite un DTE con sesión propia (thread-safe para heartbeats SSE)."""
        from app.backend.db.database import SessionLocal

        db = SessionLocal()
        try:
            worker = DteClass(db)
            dte = db.query(DteModel).filter(DteModel.id == int(dte_id)).first()
            if not dte:
                return {"status": "error", "message": f"DTE {dte_id} no encontrado"}
            return worker._generate_complete_dte(dte)
        except Exception as e:
            return {"status": "error", "message": f"Error generando DTE {dte_id}: {str(e)}"}
        finally:
            db.close()

    def _generate_complete_dte(self, dte):
        """
        Método auxiliar para generar un DTE completo (folio, PDF, etc.)
        Retorna dict con status y pdf_url
        """
        try:
            # Obtener datos del cliente
            customer = CustomerClass(self.db).get_by_rut(dte.rut)
            customer_data = json.loads(customer)
            
            # Si el DTE ya tiene folio, solo necesitamos el URL del PDF
            if dte.folio and dte.folio != 0:
                pdf_url = f"https://jisparking.com/api/backend/dtes/download_pdf/{dte.folio}/{dte.dte_type_id}"
                result = {
                    "status": "success",
                    "message": "DTE ya generado",
                    "pdf_url": pdf_url,
                    "folio": dte.folio,
                }
                if int(dte.dte_type_id or 0) == 61:
                    # Evita que el masivo marque la NC como error por falta de nc_channel.
                    result["nc_channel"] = "already_emitted"
                return result

            self._prepare_massive_emit_category(dte)
            # Crear un objeto form_data simulado
            form_data_sim = FormDataSimulator(dte, massive_emit=True)
            
            # Generar según el tipo de DTE
            if dte.dte_type_id == 39:  # Boleta electrónica (emisión v2 / SimpleFactura)
                customer_ticket_class = CustomerTicketClass(self.db)
                result = customer_ticket_class.generate_v2(form_data_sim)
                if result.get("status") != "success":
                    return {
                        "status": "error",
                        "message": result.get("message") or "Error emitir boleta v2",
                        "details": result,
                    }
                self.db.refresh(dte)
                whatsapp = result.get("whatsapp") or {}
                whatsapp_deferred = whatsapp.get("status") == "deferred"
                return {
                    "status": "success",
                    "message": result.get("message", "Ticket generado exitosamente"),
                    "whatsapp_sent": not whatsapp_deferred,
                    "whatsapp_result": whatsapp,
                    "email": result.get("email"),
                    "folio": result.get("folio"),
                }

            elif dte.dte_type_id == 33:  # Factura electrónica (emisión v2 / SimpleFactura)
                customer_bill_class = CustomerBillClass(self.db)
                result = customer_bill_class.generate_v2(form_data_sim)
                if result.get("status") != "success":
                    return {
                        "status": "error",
                        "message": result.get("message") or "Error emitir factura v2",
                        "details": result,
                    }
                self.db.refresh(dte)
                whatsapp = result.get("whatsapp") or {}
                whatsapp_deferred = whatsapp.get("status") == "deferred"
                return {
                    "status": "success",
                    "message": result.get("message", "Factura generada exitosamente"),
                    "whatsapp_sent": not whatsapp_deferred,
                    "whatsapp_result": whatsapp,
                    "email": result.get("email"),
                    "folio": result.get("folio"),
                }
            elif dte.dte_type_id == 61:  # Nota de crédito electrónica
                return self._generate_massive_credit_note(dte)
            else:
                return {"status": "error", "message": f"Tipo de DTE no soportado: {dte.dte_type_id}"}
                
        except Exception as e:
            return {"status": "error", "message": f"Error generando DTE: {str(e)}"}

    def send_massive_dtes_streaming(self, branch_office_id, dte_type_id, category_id=0):
        """
        Generador que envía WhatsApp masivamente y produce progreso en tiempo real
        Yields dict con información de progreso para cada DTE procesado
        
        Parámetros:
        - branch_office_id: ID de la sucursal (si es 0, procesa todas las sucursales)
        - dte_type_id: ID del tipo de DTE (si es 0, procesa todos los tipos)
        - category_id: categoría DTE (1 normal, 2 referencias, 3 PXQ; 0 = todas)
        """
        try:
            # Obtener DTEs del período actual
            current_period = datetime.now().strftime('%Y-%m')
            
            # Construir filtro base (el período va dentro del filtro de status;
            # NC admite hasta 2 meses anteriores)
            status_filter = self._massive_send_status_filter(dte_type_id)
            
            base_filter = [
                status_filter,
                DteModel.dte_version_id == 1,
                self._massive_send_category_filter(category_id),
            ]
            
            # Si branch_office_id es 0, procesar todas las sucursales
            if branch_office_id != 0:
                base_filter.append(DteModel.branch_office_id == branch_office_id)
            
            # Si dte_type_id es mayor que 0, filtrar por tipo de DTE
            if dte_type_id > 0:
                base_filter.append(DteModel.dte_type_id == dte_type_id)
            
            # Información de depuración para diagnóstico
            expected_status = 2
            branch_info = f"sucursal {branch_office_id}" if branch_office_id != 0 else "todas las sucursales"
            type_info = f"tipo {dte_type_id}" if dte_type_id != 0 else "todos los tipos"
            category_info = f"categoría {category_id}" if int(category_id or 0) > 0 else "todas las categorías"

            # Contar/cargar primero para que el init lleve total_dtes (la UI no quede en 0/0).
            yield {
                "type": "init",
                "period": current_period,
                "branch_office_id": branch_office_id,
                "dte_type_id": dte_type_id,
                "category_id": int(category_id or 0),
                "expected_status": expected_status,
                "total_dtes": None,
                "message": (
                    f"Buscando DTEs pendientes ({type_info}, {category_info}) "
                    f"en {branch_info}…"
                ),
            }

            dtes = self.db.query(DteModel).filter(*base_filter).all()

            # Información adicional de depuración si no hay DTEs
            if not dtes:
                # Contar DTEs en la sucursal sin filtro de status para diagnóstico
                debug_filter = [
                    DteModel.period == current_period,
                    DteModel.dte_version_id == 1
                ]
                if branch_office_id != 0:
                    debug_filter.append(DteModel.branch_office_id == branch_office_id)
                if dte_type_id > 0:
                    debug_filter.append(DteModel.dte_type_id == dte_type_id)
                
                total_in_period = self.db.query(DteModel).filter(*debug_filter).count()
                
                # Obtener información de status de DTEs existentes para diagnóstico
                status_counts = {}
                if total_in_period > 0:
                    # Contar DTEs por status_id
                    status_query = self.db.query(DteModel.status_id, func.count(DteModel.id)).filter(*debug_filter).group_by(DteModel.status_id).all()
                    for status_id, count in status_query:
                        status_counts[status_id] = count
                
                # Buscar DTEs sin filtro de dte_version_id para ver si hay con version_id diferente
                debug_filter_no_version = [
                    DteModel.period == current_period
                ]
                if branch_office_id != 0:
                    debug_filter_no_version.append(DteModel.branch_office_id == branch_office_id)
                if dte_type_id > 0:
                    debug_filter_no_version.append(DteModel.dte_type_id == dte_type_id)
                
                total_no_version_filter = self.db.query(DteModel).filter(*debug_filter_no_version).count()
                
                # Contar por dte_version_id
                version_counts = {}
                if total_no_version_filter > 0:
                    version_query = self.db.query(DteModel.dte_version_id, func.count(DteModel.id)).filter(*debug_filter_no_version).group_by(DteModel.dte_version_id).all()
                    for version_id, count in version_query:
                        version_counts[version_id] = count
                
                debug_message = f"No hay DTEs para procesar en {branch_info} de {type_info} del período {current_period}. "
                debug_message += f"Total con dte_version_id=1: {total_in_period}. "
                if total_no_version_filter > total_in_period:
                    debug_message += f"Total sin filtro de versión: {total_no_version_filter}. "
                    if version_counts:
                        version_info = ", ".join([f"version {v}: {c} DTEs" for v, c in version_counts.items()])
                        debug_message += f"Versiones encontradas: [{version_info}]. "
                if status_counts:
                    status_info = ", ".join([f"status {s}: {c} DTEs" for s, c in status_counts.items()])
                    debug_message += f"Status encontrados: [{status_info}]"
        
                yield {
                    "type": "complete",
                    "total_dtes": 0,
                    "processed": 0,
                    "successful_sends": 0,
                    "failed_sends": 0,
                    "branch_office_id": branch_office_id,
                    "dte_type_id": dte_type_id,
                    "message": debug_message
                }
                return
            
            total_dtes = len(dtes)
            successful_sends = 0
            failed_sends = 0
            processed = 0

            yield {
                "type": "init",
                "period": current_period,
                "branch_office_id": branch_office_id,
                "dte_type_id": dte_type_id,
                "category_id": int(category_id or 0),
                "expected_status": expected_status,
                "total_dtes": total_dtes,
                "message": (
                    f"Iniciando envío masivo de {total_dtes} DTE(s) "
                    f"({type_info}, {category_info}) en {branch_info}"
                ),
            }

            # Procesar cada DTE individualmente
            for i, dte in enumerate(dtes, 1):
                try:
                    processed += 1

                    # Enviar progreso ANTES de emitir (NC v2 puede tardar >1 min en SF).
                    yield {
                        "type": "progress",
                        "current": i,
                        "total": total_dtes,
                        "percentage": round((i / total_dtes) * 100, 2),
                        "processing_dte": {
                            "id": dte.id,
                            "rut": dte.rut,
                            "dte_type_id": dte.dte_type_id,
                            "folio": getattr(dte, "folio", None),
                            "denied_folio": getattr(dte, "denied_folio", None),
                        },
                        "successful_sends": successful_sends,
                        "failed_sends": failed_sends,
                        "message": (
                            f"Procesando DTE {i}/{total_dtes} "
                            f"(id={dte.id}, tipo={dte.dte_type_id}, rut={dte.rut}). "
                            f"Si es NC v2 puede demorar por SimpleFactura…"
                        ),
                    }
                    
                    # VERIFICACIÓN 1: Verificar que el DTE no haya sido procesado ya (evita race conditions)
                    # Refrescar el DTE desde la BD para obtener el status más reciente
                    self.db.refresh(dte)
                    
                    # Si el status ya es 4 o 5, significa que ya fue procesado (posiblemente por otra instancia)
                    if dte.status_id in [4, 5]:
                        failed_sends += 1
                        yield {
                            "type": "dte_result",
                            "dte_id": dte.id,
                            "status": "already_processed",
                            "message": f"DTE ya fue procesado anteriormente (status: {dte.status_id})",
                            "current": i,
                            "total": total_dtes
                        }
                        continue
                    
                    # VERIFICACIÓN 2: duplicados
                    # Boletas/facturas: mismo RUT+tipo+periodo+sucursal ya emitido.
                    # NC (61): NUNCA por RUT (un cliente puede tener muchas NC).
                    # Solo bloquear si ya existe NC emitida para el mismo denied_folio.
                    if int(dte.dte_type_id or 0) == 61:
                        denied = getattr(dte, "denied_folio", None)
                        existing_dte = None
                        if denied not in (None, "", 0, "0"):
                            existing_dte = (
                                self.db.query(DteModel)
                                .filter(
                                    DteModel.dte_type_id == 61,
                                    DteModel.denied_folio == str(denied),
                                    DteModel.status_id.in_([4, 5]),
                                    DteModel.id != dte.id,
                                )
                                .first()
                            )
                    else:
                        duplicate_filter = [
                            DteModel.rut == dte.rut,
                            DteModel.dte_type_id == dte.dte_type_id,
                            DteModel.period == current_period,
                            DteModel.dte_version_id == 1,
                            DteModel.status_id.in_([4, 5]),
                            DteModel.id != dte.id,
                            DteModel.branch_office_id == dte.branch_office_id,
                        ]
                        existing_dte = self.db.query(DteModel).filter(*duplicate_filter).first()

                    if existing_dte:
                        print(
                            f"⚠️ DTE duplicado detectado: ID {dte.id} - Cliente {dte.rut} - "
                            f"Ya existe ID {existing_dte.id} (folio {existing_dte.folio})"
                        )
                        self.db.delete(dte)
                        self.db.commit()

                        failed_sends += 1
                        yield {
                            "type": "dte_result",
                            "dte_id": dte.id,
                            "status": "duplicate_deleted",
                            "message": f"DTE duplicado eliminado (ya existe folio {existing_dte.folio})",
                            "current": i,
                            "total": total_dtes,
                        }
                        continue

                    # Generar en hilo con sesión propia y heartbeats SSE cada 15s
                    # (NC/SF puede bloquear >3 min; sin esto la barra no avanza).
                    generation_result = None
                    with ThreadPoolExecutor(max_workers=1) as pool:
                        future = pool.submit(self._generate_complete_dte_by_id, dte.id)
                        while True:
                            done, _ = wait([future], timeout=15, return_when=FIRST_COMPLETED)
                            if done:
                                generation_result = future.result()
                                break
                            yield {
                                "type": "heartbeat",
                                "current": i,
                                "total": total_dtes,
                                "percentage": round((i / total_dtes) * 100, 2),
                                "processing_dte": {
                                    "id": dte.id,
                                    "rut": dte.rut,
                                    "dte_type_id": dte.dte_type_id,
                                    "folio": getattr(dte, "folio", None),
                                    "denied_folio": getattr(dte, "denied_folio", None),
                                },
                                "successful_sends": successful_sends,
                                "failed_sends": failed_sends,
                                "message": (
                                    f"Aún emitiendo DTE {i}/{total_dtes} "
                                    f"(id={dte.id}, tipo={dte.dte_type_id}). "
                                    f"SimpleFactura/LibreDTE en curso…"
                                ),
                            }

                    # Refrescar estado local tras emisión en otra sesión
                    try:
                        self.db.expire(dte)
                        self.db.refresh(dte)
                    except Exception:
                        dte = (
                            self.db.query(DteModel)
                            .filter(DteModel.id == dte.id)
                            .first()
                        ) or dte
                    
                    if not generation_result or generation_result.get("status") == "error":
                        failed_sends += 1
                        yield {
                            "type": "dte_result",
                            "dte_id": dte.id,
                            "status": "generation_error",
                            "message": (generation_result or {}).get("message", "Error en generación"),
                            "current": i,
                            "total": total_dtes
                        }
                        continue
                    
                    # Refrescar el objeto DTE desde la BD para obtener cambios
                    self.db.refresh(dte)
                    
                    # Verificar y asegurar que el status se actualizó correctamente
                    # Para notas de crédito (tipo 61), el status debe ser 5
                    # Para otros tipos (33, 39), el status debe ser 4
                    if dte.dte_type_id == 61:
                        if dte.status_id != 5:
                            dte.status_id = 5
                            self.db.commit()
                            self.db.refresh(dte)
                    else:
                        if dte.status_id != 4:
                            dte.status_id = 4
                            self.db.commit()
                            self.db.refresh(dte)
                    
                    # Obtener datos del cliente
                    customer_name = "Cliente no encontrado"
                    customer_phone = None
                    
                    customer_class = CustomerClass(self.db)
                    customer_response = customer_class.get_by_rut(dte.rut)
                    
                    if customer_response and customer_response != "No se encontraron datos para el campo especificado." and not customer_response.startswith("Error:"):
                        try:
                            customer_data = json.loads(customer_response)
                            if customer_data and 'customer_data' in customer_data:
                                customer_name = customer_data['customer_data'].get('customer', 'Cliente no encontrado')
                                customer_phone = customer_data['customer_data'].get('phone', 'No disponible')
                        except (json.JSONDecodeError, TypeError, AttributeError) as e:
                            # Si hay error parseando el JSON o accediendo a los datos, usar valores por defecto
                            customer_name = "Cliente no encontrado"
                            customer_phone = "No disponible"

                    try:
                        remaining_status_filter = self._massive_send_status_filter(dte_type_id)
                        remaining_filter = [
                            remaining_status_filter,
                            DteModel.dte_version_id == 1,
                            self._massive_send_category_filter(category_id),
                        ]
                        if branch_office_id != 0:
                            remaining_filter.append(DteModel.branch_office_id == branch_office_id)
                        if dte_type_id > 0:
                            remaining_filter.append(DteModel.dte_type_id == dte_type_id)
                        remaining_dtes = self.db.query(DteModel).filter(*remaining_filter).count()
                    except Exception:
                        remaining_dtes = 0
                    
                    # NC: sin WhatsApp; solo se informa la emisión.
                    if dte.dte_type_id == 61:
                        email_result = generation_result.get("email") or {}
                        channel = generation_result.get("nc_channel") or "unknown"
                        if channel in ("simplefactura_v2", "libredte", "already_emitted"):
                            successful_sends += 1
                            if channel == "simplefactura_v2":
                                msg = "NC v2 emitida (sin WhatsApp)"
                            elif channel == "libredte":
                                msg = "NC LibreDTE emitida (sin WhatsApp)"
                            else:
                                msg = "NC ya estaba emitida"
                            yield {
                                "type": "dte_result",
                                "dte_id": dte.id,
                                "dte_type_id": 61,
                                "folio": generation_result.get("folio") or getattr(dte, "folio", None),
                                "rut": dte.rut,
                                "status": "success",
                                "message": msg,
                                "customer_name": customer_name,
                                "customer_phone": customer_phone,
                                "current": i,
                                "total": total_dtes,
                                "remaining_dtes": remaining_dtes,
                                "email": email_result,
                                "nc_channel": channel,
                            }
                        else:
                            failed_sends += 1
                            yield {
                                "type": "dte_result",
                                "dte_id": dte.id,
                                "dte_type_id": 61,
                                "rut": dte.rut,
                                "status": "generation_error",
                                "message": email_result.get("message")
                                or generation_result.get("message")
                                or "Error NC masiva",
                                "current": i,
                                "total": total_dtes,
                                "remaining_dtes": remaining_dtes,
                                "email": email_result,
                                "nc_channel": channel,
                            }
                        continue

                    # Enviar WhatsApp (v2 boletas; reintentar si falló en emisión)
                    whatsapp_class = WhatsappClass(self.db)
                    whatsapp_response = self._resolve_massive_whatsapp(
                        dte, whatsapp_class, generation_result
                    )
                    
                    # Obtener contador actualizado desde DteModel
                    try:
                        # Usar la misma lógica de filtro que al inicio
                        remaining_status_filter = self._massive_send_status_filter(dte_type_id)
                        
                        remaining_filter = [
                            remaining_status_filter,
                            DteModel.dte_version_id == 1,
                            self._massive_send_category_filter(category_id),
                        ]
                        
                        # Si branch_office_id no es 0, filtrar por sucursal específica
                        if branch_office_id != 0:
                            remaining_filter.append(DteModel.branch_office_id == branch_office_id)
                        
                        if dte_type_id > 0:
                            remaining_filter.append(DteModel.dte_type_id == dte_type_id)
                        
                        remaining_dtes = self.db.query(DteModel).filter(*remaining_filter).count()
                    except:
                        remaining_dtes = 0
                    
                    if self._whatsapp_v2_accepted(whatsapp_response):
                        successful_sends += 1
                        
                        yield {
                            "type": "dte_result",
                            "dte_id": dte.id,
                            "status": "success",
                            "message": "WhatsApp enviado exitosamente",
                            "customer_name": customer_name,
                            "customer_phone": customer_phone,
                            "current": i,
                            "total": total_dtes,
                            "remaining_dtes": remaining_dtes,
                            "whatsapp_status": whatsapp_response.get("status"),
                            "whatsapp_response": whatsapp_response
                        }
                    else:
                        failed_sends += 1
                        yield {
                            "type": "dte_result",
                            "dte_id": dte.id,
                            "status": "whatsapp_error",
                            "message": f"Error enviando WhatsApp: {whatsapp_response.get('message') if whatsapp_response else 'Sin respuesta'}",
                            "current": i,
                            "total": total_dtes,
                            "remaining_dtes": remaining_dtes,
                            "whatsapp_status": whatsapp_response.get("status") if whatsapp_response else "no_response",
                            "whatsapp_response": whatsapp_response
                        }
                        
                except Exception as e:
                    # Rollback en caso de error
                    self.db.rollback()
                    failed_sends += 1
                    processed += 1
                    
                    # Obtener contador actualizado incluso en errores
                    try:
                        # Usar la misma lógica de filtro que al inicio
                        error_status_filter = self._massive_send_status_filter(dte_type_id)
                        
                        error_remaining_filter = [
                            error_status_filter,
                            DteModel.dte_version_id == 1,
                            self._massive_send_category_filter(category_id),
                        ]
                        
                        # Si branch_office_id no es 0, filtrar por sucursal específica
                        if branch_office_id != 0:
                            error_remaining_filter.append(DteModel.branch_office_id == branch_office_id)
                        if dte_type_id > 0:
                            error_remaining_filter.append(DteModel.dte_type_id == dte_type_id)
                        
                        remaining_dtes = self.db.query(DteModel).filter(*error_remaining_filter).count()
                    except:
                        remaining_dtes = 0
                    
                    # Detectar si es error de duplicado
                    if "Duplicate entry" in str(e):
                        yield {
                            "type": "dte_result",
                            "dte_id": dte.id,
                            "status": "duplicate_error",
                            "message": f"DTE duplicado detectado: {str(e)}",
                            "current": i,
                            "total": total_dtes,
                            "remaining_dtes": remaining_dtes,
                            "whatsapp_status": "not_sent",
                            "whatsapp_response": None
                        }
                    else:
                        yield {
                            "type": "dte_result",
                            "dte_id": dte.id,
                            "status": "error",
                            "message": f"Error procesando DTE: {str(e)}",
                            "current": i,
                            "total": total_dtes,
                            "remaining_dtes": remaining_dtes,
                            "whatsapp_status": "not_sent",
                            "whatsapp_response": None
                        }
            
            # Obtener contador actualizado desde DteModel
            try:
                # Usar la misma lógica de filtro que al inicio
                final_status_filter = self._massive_send_status_filter(dte_type_id)
                
                final_remaining_filter = [
                    final_status_filter,
                    DteModel.dte_version_id == 1,
                    self._massive_send_category_filter(category_id),
                ]
                
                # Si branch_office_id no es 0, filtrar por sucursal específica
                if branch_office_id != 0:
                    final_remaining_filter.append(DteModel.branch_office_id == branch_office_id)
                
                # Si dte_type_id es mayor que 0, filtrar por tipo de DTE
                if dte_type_id > 0:
                    final_remaining_filter.append(DteModel.dte_type_id == dte_type_id)
                
                remaining_dtes = self.db.query(DteModel).filter(*final_remaining_filter).count()
                branch_info = f" (sucursal {branch_office_id})" if branch_office_id != 0 else " (todas las sucursales)"
                print(f"✅ DTEs restantes por enviar{branch_info}: {remaining_dtes}")
            except Exception as e:
                remaining_dtes = 0
                print(f"⚠️ Error al obtener contador actualizado: {str(e)}")
            
            # Resultado final
            if branch_office_id != 0:
                # Obtener el nombre de la sucursal
                branch_office = self.db.query(BranchOfficeModel).filter(BranchOfficeModel.id == branch_office_id).first()
                branch_name = branch_office.branch_office if branch_office else f"Sucursal {branch_office_id}"
                branch_scope = f" ({branch_name})"
            else:
                branch_scope = " (todas las sucursales)"
      
            yield {
                "type": "complete",
                "period": current_period,
                "total_dtes": total_dtes,
                "processed": processed,
                "successful_sends": successful_sends,
                "failed_sends": failed_sends,
                "remaining_dtes": remaining_dtes,
                "branch_office_id": branch_office_id,
                "message": f"Envío masivo completado{branch_scope}. {successful_sends} exitosos, {failed_sends} fallidos. Restantes: {remaining_dtes}"
            }
            
        except Exception as e:
            yield {
                "type": "error",
                "message": f"Error en envío masivo: {str(e)}"
            }

    def debug_dte_type_61_status(self, branch_office_id=None):
        """
        Función de debug para verificar el status de DTEs tipo 61
        """
        try:
            current_period = datetime.now().strftime('%Y-%m')
            
            # Filtro base
            filters = [
                DteModel.dte_type_id == 61,
                DteModel.dte_version_id == 1,
                DteModel.period == current_period
            ]
            
            if branch_office_id:
                filters.append(DteModel.branch_office_id == branch_office_id)
            
            # Contar por status
            status_counts = self.db.query(
                DteModel.status_id, 
                func.count(DteModel.id)
            ).filter(*filters).group_by(DteModel.status_id).all()
            
            # Obtener detalles de algunos DTEs
            sample_dtes = self.db.query(
                DteModel.id,
                DteModel.folio, 
                DteModel.status_id,
                DteModel.rut,
                DteModel.branch_office_id,
                DteModel.period
            ).filter(*filters).limit(10).all()
            
            result = {
                "period": current_period,
                "branch_office_id": branch_office_id,
                "total_type_61": sum([count for _, count in status_counts]),
                "status_breakdown": {status: count for status, count in status_counts},
                "sample_dtes": [
                    {
                        "id": dte.id,
                        "folio": dte.folio,
                        "status_id": dte.status_id,
                        "rut": dte.rut,
                        "branch_office_id": dte.branch_office_id,
                        "period": dte.period
                    } for dte in sample_dtes
                ]
            }
            
            return result
            
        except Exception as e:
            return {"error": str(e)}

    def get_dte_data(self, dte_type_id: int, folio: int, issuer: str = "76063822"):
        try:
            url = f"https://libredte.cl/api/dte/dte_emitidos/info/{dte_type_id}/{folio}/{issuer}"
            token = "JXou3uyrc7sNnP2ewOCX38tWZ6BTm4D1"
            
            headers = {
                'Accept': 'application/json',
                'Authorization': f'Bearer {token}'
            }
            
            print(f"Consultando LibreDTE: {url}")
            
            response = requests.get(url, headers=headers)
            
            if response.status_code == 200:
                data = response.json()
                return {
                    "status": "success",
                    "status_code": response.status_code,
                    "data": data
                }
            else:
                return {
                    "status": "error",
                    "status_code": response.status_code,
                    "message": f"Error al consultar LibreDTE: {response.text}",
                    "data": None
                }
                
        except requests.exceptions.RequestException as e:
            return {
                "status": "error",
                "status_code": None,
                "message": f"Error de conexión con LibreDTE: {str(e)}",
                "data": None
            }
        except Exception as e:
            return {
                "status": "error", 
                "status_code": None,
                "message": f"Error inesperado: {str(e)}",
                "data": None
            }

    def check_dtes_repetidos(self):
        """
        Lee todos los registros de la tabla dtes_repetidos y consulta información
        detallada de cada uno en LibreDTE
        """
        try:
            # 1. Obtener todos los registros de dtes_repetidos
            result = self.db.execute(text("SELECT id, folio, razon_social, dte_type_id FROM dtes_repetidos"))
            dtes_repetidos = result.fetchall()
            
            print(f"\n=== MOSTRANDO TODOS LOS REGISTROS DE dtes_repetidos ===")
            print(f"Total de registros: {len(dtes_repetidos)}\n")
            
            for idx, dte_repetido in enumerate(dtes_repetidos, 1):
                id_db = dte_repetido[0]
                folio = dte_repetido[1]
                razon_social = dte_repetido[2]
                dte_type_id = dte_repetido[3]
                
                print(f"Registro #{idx}:")
                print(f"  ID: {id_db}")
                print(f"  Folio: {folio}")
                print(f"  Razón Social: {razon_social}")
                print(f"  Tipo DTE: {dte_type_id}")
                print()
            
            if not dtes_repetidos:
                return {
                    "status": "success",
                    "message": "No hay DTEs repetidos en la tabla",
                    "total": 0,
                    "data": []
                }
            
            token = "JXou3uyrc7sNnP2ewOCX38tWZ6BTm4D1"
            issuer = "76063822"
            
            headers = {
                'Accept': '*/*'
            }
            
            results = []
            
            print(f"\n=== CONSULTANDO INFORMACIÓN EN LIBREDTE ===")
            
            # 2. Consultar cada DTE en LibreDTE
            for dte_repetido in dtes_repetidos:
                id_db = dte_repetido[0]
                folio = dte_repetido[1]
                razon_social = dte_repetido[2]
                dte_type_id = dte_repetido[3]
                
                # Construir URL del endpoint de cobro
                url = f"https://libredte.cl/api/dte/dte_emitidos/cobro/{dte_type_id}/{folio}/{issuer}"
                url += "?getDocumento=0&getDetalle=0&getLinks=0"
                
                print(f"\nConsultando folio {folio} (tipo {dte_type_id}): {url}")
                
                try:
                    # Agregar el token en el header de autorización
                    request_headers = {
                        'Accept': '*/*',
                        'Authorization': f'Bearer {token}'
                    }
                    
                    response = requests.get(url, headers=request_headers)
                    
                    if response.status_code == 200:
                        dte_info = response.json()
                        
                        # Determinar si está pagado (verificar el campo "pagado" en la respuesta)
                        pagado = 1 if dte_info.get("pagado") else 0
                        
                        # Actualizar el campo pagado en la tabla dtes_repetidos
                        try:
                            update_sql = text(f"UPDATE dtes_repetidos SET pagado = {pagado} WHERE id = {id_db}")
                            self.db.execute(update_sql)
                            self.db.commit()
                            print(f"  ✓ Información obtenida para folio {folio} - Pagado: {pagado}")
                        except Exception as update_error:
                            print(f"  ⚠ Error al actualizar pagado para folio {folio}: {str(update_error)}")
                        
                        # Imprimir la información completa del DTE
                        print(f"  📄 Datos completos del DTE:")
                        print(f"     {json.dumps(dte_info, indent=6, ensure_ascii=False)}")
                        
                        results.append({
                            "id": id_db,
                            "folio": folio,
                            "razon_social": razon_social,
                            "dte_type_id": dte_type_id,
                            "pagado": pagado,
                            "status": "success",
                            "libredte_data": dte_info
                        })
                    else:
                        results.append({
                            "id": id_db,
                            "folio": folio,
                            "razon_social": razon_social,
                            "dte_type_id": dte_type_id,
                            "status": "error",
                            "message": f"Error HTTP {response.status_code}: {response.text}"
                        })
                        
                        print(f"  ✗ Error al consultar folio {folio}: {response.status_code}")
                        
                except Exception as e:
                    results.append({
                        "id": id_db,
                        "folio": folio,
                        "razon_social": razon_social,
                        "dte_type_id": dte_type_id,
                        "status": "error",
                        "message": f"Error en la consulta: {str(e)}"
                    })
                    
                    print(f"  ✗ Error al consultar folio {folio}: {str(e)}")
            
            print(f"\n=== VERIFICACIÓN COMPLETADA ===")
            print(f"Total procesados: {len(results)}")
            
            return {
                "status": "success",
                "total": len(results),
                "data": results
            }
            
        except Exception as e:
            return {
                "status": "error",
                "message": f"Error al verificar DTEs repetidos: {str(e)}",
                "data": None
            }

    def dtes_update_repetidos(self):
        """
        Actualiza los DTEs repetidos:
        1. Si hay registros con pagado=1, busca el folio en dtes y actualiza status_id=5 y el folio de los otros registros
        2. Si todos tienen pagado=0, busca cuál folio existe en dtes y marca existencia=1
        """
        try:
            # Obtener solo los registros donde existencia es NULL
            result = self.db.execute(text("SELECT id, folio, razon_social, dte_type_id, pagado FROM dtes_repetidos WHERE existencia IS NULL ORDER BY razon_social, folio"))
            all_dtes = result.fetchall()
            
            if not all_dtes:
                return {
                    "status": "success",
                    "message": "No hay DTEs repetidos para procesar",
                    "total": 0,
                    "processed": 0
                }
            
            # Agrupar por razón social
            grouped_by_razon_social = {}
            for dte_rep in all_dtes:
                id_db, folio, razon_social, dte_type_id, pagado = dte_rep
                
                if razon_social not in grouped_by_razon_social:
                    grouped_by_razon_social[razon_social] = []
                
                grouped_by_razon_social[razon_social].append({
                    "id": id_db,
                    "folio": folio,
                    "dte_type_id": dte_type_id,
                    "pagado": pagado
                })
            
            print(f"\n=== PROCESANDO {len(grouped_by_razon_social)} RAZONES SOCIALES ===\n")
            
            processed_count = 0
            results = []
            
            for razon_social, dtes_list in grouped_by_razon_social.items():
                print(f"\nProcesando: {razon_social} ({len(dtes_list)} registros)")
                
                # Verificar si hay algún registro con pagado = 1
                pagado_registros = [d for d in dtes_list if d["pagado"] == 1]
                no_pagado_registros = [d for d in dtes_list if d["pagado"] == 0]
                
                # SIEMPRE actualizar existencia para todos los registros
                for dte_rep in dtes_list:
                    folio_check = dte_rep["folio"]
                    id_rep = dte_rep["id"]
                    
                    dte_db = self.db.query(DteModel).filter(
                        DteModel.folio == folio_check,
                        DteModel.dte_version_id == 1
                    ).first()
                    
                    existencia = 1 if dte_db else 0
                    update_sql = text(f"UPDATE dtes_repetidos SET existencia = {existencia} WHERE id = {id_rep}")
                    self.db.execute(update_sql)
                    self.db.commit()
                
                if pagado_registros:
                    # CASO 1: Hay al menos un registro con pagado = 1
                    print(f"  ✓ Tiene {len(pagado_registros)} registro(s) pagado(s)")
                    
                    for pagado_dte in pagado_registros:
                        folio_pagado = pagado_dte["folio"]
                        
                        # Buscar este folio en la tabla dtes
                        dte_db = self.db.query(DteModel).filter(
                            DteModel.folio == folio_pagado,
                            DteModel.dte_version_id == 1
                        ).first()
                        
                        if not dte_db:
                            print(f"  ⚠ Folio pagado {folio_pagado} NO existe en dtes, buscando otros folios...")
                            
                            # Buscar los otros folios en dtes
                            for otro_dte in no_pagado_registros:
                                otro_folio = otro_dte["folio"]
                                dte_db = self.db.query(DteModel).filter(
                                    DteModel.folio == otro_folio,
                                    DteModel.dte_version_id == 1
                                ).first()
                                
                                if dte_db:
                                    print(f"  ✓ Folio alternativo {otro_folio} ENCONTRADO en dtes")
                                    # Actualizar este DTE: cambiar status_id a 5 y folio al pagado
                                    dte_db.status_id = 5
                                    dte_db.folio = folio_pagado
                                    self.db.commit()
                                    
                                    print(f"  ✓ DTE actualizado: status_id=5, folio={folio_pagado}")
                                    
                                    results.append({
                                        "razon_social": razon_social,
                                        "folio_original": otro_folio,
                                        "folio_actualizado": folio_pagado,
                                        "status": "updated",
                                        "message": f"DTE actualizado con folio pagado {folio_pagado}"
                                    })
                                    processed_count += 1
                                    break
                            else:
                                print(f"  ✗ Ningún folio encontrado en dtes para {razon_social}")
                                results.append({
                                    "razon_social": razon_social,
                                    "status": "not_found",
                                    "message": "Ningún folio existe en dtes"
                                })
                        else:
                            print(f"  ✓ Folio pagado {folio_pagado} EXISTE en dtes")
                            # Actualizar status_id a 5
                            dte_db.status_id = 5
                            self.db.commit()
                            
                            print(f"  ✓ DTE actualizado: status_id=5")
                            
                            results.append({
                                "razon_social": razon_social,
                                "folio": folio_pagado,
                                "status": "updated",
                                "message": f"Status actualizado a 5 para folio {folio_pagado}"
                            })
                            processed_count += 1
                
                else:
                    # CASO 2: Todos tienen pagado = 0
                    print(f"  ⚠ Todos los registros tienen pagado=0 ({len(no_pagado_registros)} registros)")
                    print(f"  ℹ Campo 'existencia' ya actualizado para todos los registros")
                    
                    results.append({
                        "razon_social": razon_social,
                        "status": "no_pagado",
                        "message": f"Todos los registros sin pagar - existencia actualizada"
                    })
            
            print(f"\n=== PROCESAMIENTO COMPLETADO ===")
            print(f"Total procesados: {processed_count}")
            
            return {
                "status": "success",
                "total_razon_social": len(grouped_by_razon_social),
                "processed": processed_count,
                "results": results
            }
            
        except Exception as e:
            self.db.rollback()
            return {
                "status": "error",
                "message": f"Error al actualizar DTEs repetidos: {str(e)}",
                "data": None
            }

    def new_create_nc(self, rol_id=1):
        """
        Crea notas de crédito para registros de dtes_repetidos donde:
        - pagado = 0
        - existencia = 0
        - nc = 0
        
        Genera NC vía LibreDTE y actualiza nc=1 después de cada creación exitosa.
        """
        try:
            print("\n=== NEW CREATE NC - VERSIÓN SIMPLIFICADA ===")
            
            # Consultar registros con los criterios especificados
            query = text("""
                SELECT id, folio, razon_social, dte_type_id, pagado, existencia, nc
                FROM dtes_repetidos
                WHERE pagado = 0 AND existencia = 0 AND nc = 0
                ORDER BY razon_social, folio
            """)
            
            result = self.db.execute(query)
            records = result.fetchall()
            
            print(f"📊 Total de registros encontrados: {len(records)}")
            
            if len(records) == 0:
                return {
                    "status": "success",
                    "message": "No hay registros para procesar",
                    "nc_created": 0,
                    "errors": []
                }
            
            # Mostrar resumen
            print("\n📋 REGISTROS A PROCESAR:")
            print("=" * 80)
            for record in records:
                record_id, folio, razon_social, dte_type_id, pagado, existencia, nc = record
                print(f"  ID: {record_id} | Folio: {folio} | Cliente: {razon_social} | Tipo: {dte_type_id}")
            print("=" * 80)
            
            # Inicializar contadores
            nc_created_count = 0
            errors = []
            customer_ticket_bill_class = CustomerTicketBillClass(self.db)
            
            print("\n🚀 INICIANDO GENERACIÓN DE NCs...\n")
            import sys
            sys.stdout.flush()
            
            # Procesar cada registro
            for idx, record in enumerate(records, 1):
                record_id, folio, razon_social, dte_type_id, pagado, existencia, nc = record
                
                print(f"\n[{idx}/{len(records)}] Procesando folio {folio} - {razon_social}")
                sys.stdout.flush()
                
                try:
                    # Buscar un DTE de referencia del mismo cliente en la tabla dtes
                    # Primero intentamos encontrar el mismo folio en dtes (aunque existencia=0, puede haber casos edge)
                    reference_dte = self.db.query(DteModel).filter(
                        DteModel.folio == folio,
                        DteModel.dte_type_id == dte_type_id,
                        DteModel.dte_version_id == 1,
                        DteModel.period == '2025-12'
                    ).first()
                    
                    # Si no existe, buscar cualquier DTE del mismo tipo para obtener datos del cliente
                    if not reference_dte:
                        # Intentar buscar por razón social en dtes_repetidos con existencia=1
                        ref_query = text("""
                            SELECT folio, dte_type_id 
                            FROM dtes_repetidos 
                            WHERE razon_social = :razon_social AND existencia = 1
                            LIMIT 1
                        """)
                        ref_result = self.db.execute(ref_query, {"razon_social": razon_social}).fetchone()
                        
                        if ref_result:
                            ref_folio, ref_dte_type_id = ref_result
                            reference_dte = self.db.query(DteModel).filter(
                                DteModel.folio == ref_folio,
                                DteModel.dte_type_id == ref_dte_type_id
                            ).first()
                    
                    if not reference_dte:
                        error_msg = f"No se encontró DTE de referencia para {razon_social} - folio {folio}"
                        print(f"  ✗ {error_msg}")
                        errors.append(error_msg)
                        continue
                    
                    print(f"  ✓ DTE referencia: RUT={reference_dte.rut}, Total={reference_dte.total}")
                    
                    # Obtener datos del cliente
                    customer = CustomerClass(self.db).get_by_rut(reference_dte.rut)
                    
                    try:
                        customer_data = json.loads(customer)
                        if not isinstance(customer_data, dict) or 'customer_data' not in customer_data:
                            error_msg = f"Error: Invalid customer data format for RUT {reference_dte.rut}"
                            print(f"  ✗ {error_msg}")
                            errors.append(error_msg)
                            continue
                    except json.JSONDecodeError as e:
                        error_msg = f"Error: Invalid JSON from customer lookup for RUT {reference_dte.rut}"
                        print(f"  ✗ {error_msg}")
                        errors.append(error_msg)
                        continue
                    
                    # Obtener fecha del DTE de referencia
                    dte_date = reference_dte.added_date.strftime('%Y-%m-%d') if reference_dte.added_date else datetime.now().strftime('%Y-%m-%d')
                    
                    # Paso 1: Pre-generar NC
                    print(f"  Paso 1: Pre-generando NC...")
                    code = customer_ticket_bill_class.pre_generate_credit_note_ticket(
                        customer_data=customer_data,
                        dte_type_id=dte_type_id,
                        folio=folio,
                        cash_amount=reference_dte.cash_amount,
                        added_date=dte_date
                    )
                    
                    if code is None:
                        error_msg = f"Error al pre-generar NC para folio {folio}: code es None"
                        print(f"  ✗ {error_msg}")
                        errors.append(error_msg)
                        continue
                    
                    if code == 402:
                        error_msg = f"LibreDTE payment required para folio {folio}"
                        print(f"  ✗ {error_msg}")
                        errors.append(error_msg)
                        continue
                    
                    print(f"  ✓ Code: {code}")
                    
                    # Paso 2: Generar NC con LibreDTE
                    print(f"  Paso 2: Generando NC con LibreDTE...")
                    folio_generated = customer_ticket_bill_class.generate_credit_note_ticket(
                        customer_rut=reference_dte.rut,
                        code=code,
                        dte_type_id=dte_type_id
                    )
                    
                    if folio_generated is None:
                        error_msg = f"Error al generar NC para folio {folio}: LibreDTE retornó None"
                        print(f"  ✗✗✗ {error_msg}")
                        errors.append(error_msg)
                        continue
                    
                    print(f"  ✓✓✓ NC CREADA EXITOSAMENTE ✓✓✓")
                    print(f"  📋 Folio NC generado: {folio_generated}")
                    print(f"  📋 Folio original: {folio}")
                    print(f"  📋 Cliente: {razon_social}")
                    
                    # Actualizar nc=1 en dtes_repetidos
                    update_query = text("UPDATE dtes_repetidos SET nc = 1 WHERE id = :record_id")
                    self.db.execute(update_query, {"record_id": record_id})
                    self.db.commit()
                    
                    print(f"  ✓ Actualizado nc=1 en dtes_repetidos")
                    
                    nc_created_count += 1
                    
                except Exception as e:
                    error_msg = f"Error al procesar folio {folio}: {str(e)}"
                    print(f"  ✗ {error_msg}")
                    errors.append(error_msg)
                    self.db.rollback()
                    continue
            
            print(f"\n{'='*80}")
            print(f"✅ PROCESO COMPLETADO")
            print(f"{'='*80}")
            print(f"Total registros procesados: {len(records)}")
            print(f"NCs creadas: {nc_created_count}")
            print(f"Errores: {len(errors)}")
            
            return {
                "status": "success",
                "message": f"Proceso completado: {nc_created_count} NCs creadas",
                "total_records": len(records),
                "nc_created": nc_created_count,
                "errors": errors
            }
            
        except Exception as e:
            self.db.rollback()
            return {
                "status": "error",
                "message": f"Error al crear NCs: {str(e)}",
                "nc_created": 0,
                "errors": [str(e)]
            }

    def create_nc_from_existing(self, folio_list=None):
        """
        Crea NCs para folios específicos que SÍ existen en la tabla dtes.
        Usa los datos del propio DTE en dtes (no busca referencia).
        
        Args:
            folio_list: Lista de folios a procesar. Si es None, procesa los nuevos 3 folios.
        """
        try:
            print("\n=== CREATE NC FROM EXISTING DTES ===")
            
            # Si no se proporciona lista, usar los 3 nuevos folios
            if folio_list is None:
                folio_list = [15807332, 15807330, 15807329]
            
            print(f"📊 Folios a procesar: {folio_list}")
            
            nc_created_count = 0
            errors = []
            customer_ticket_bill_class = CustomerTicketBillClass(self.db)
            
            print("\n🚀 INICIANDO GENERACIÓN DE NCs...\n")
            import sys
            sys.stdout.flush()
            
            for idx, folio in enumerate(folio_list, 1):
                print(f"\n[{idx}/{len(folio_list)}] Procesando folio {folio}")
                sys.stdout.flush()
                
                try:
                    # Buscar el DTE directamente en la tabla dtes
                    # Intentar primero con tipo 39 (boleta)
                    dte = self.db.query(DteModel).filter(
                        DteModel.folio == folio,
                        DteModel.dte_type_id == 39
                    ).first()
                    
                    # Si no se encuentra, intentar con tipo 33 (factura)
                    if not dte:
                        dte = self.db.query(DteModel).filter(
                            DteModel.folio == folio,
                            DteModel.dte_type_id == 33
                        ).first()
                    
                    if not dte:
                        error_msg = f"DTE con folio {folio} NO existe en la base de datos"
                        print(f"  ✗ {error_msg}")
                        errors.append(error_msg)
                        continue
                    
                    print(f"  ✓ DTE encontrado: RUT={dte.rut}, Tipo={dte.dte_type_id}, Total={dte.total}")
                    
                    # Obtener datos del cliente
                    customer = CustomerClass(self.db).get_by_rut(dte.rut)
                    
                    try:
                        customer_data = json.loads(customer)
                        if not isinstance(customer_data, dict) or 'customer_data' not in customer_data:
                            error_msg = f"Error: Invalid customer data format for RUT {dte.rut}"
                            print(f"  ✗ {error_msg}")
                            errors.append(error_msg)
                            continue
                    except json.JSONDecodeError as e:
                        error_msg = f"Error: Invalid JSON from customer lookup for RUT {dte.rut}"
                        print(f"  ✗ {error_msg}")
                        errors.append(error_msg)
                        continue
                    
                    # Obtener fecha del DTE
                    dte_date = dte.added_date.strftime('%Y-%m-%d') if dte.added_date else datetime.now().strftime('%Y-%m-%d')
                    
                    # Paso 1: Pre-generar NC
                    print(f"  Paso 1: Pre-generando NC...")
                    code = customer_ticket_bill_class.pre_generate_credit_note_ticket(
                        customer_data=customer_data,
                        dte_type_id=dte.dte_type_id,
                        folio=folio,
                        cash_amount=dte.cash_amount,
                        added_date=dte_date
                    )
                    
                    if code is None:
                        error_msg = f"Error al pre-generar NC para folio {folio}: code es None"
                        print(f"  ✗ {error_msg}")
                        errors.append(error_msg)
                        continue
                    
                    if code == 402:
                        error_msg = f"LibreDTE payment required para folio {folio}"
                        print(f"  ✗ {error_msg}")
                        errors.append(error_msg)
                        continue
                    
                    print(f"  ✓ Code: {code}")
                    
                    # Paso 2: Generar NC con LibreDTE
                    print(f"  Paso 2: Generando NC con LibreDTE...")
                    folio_generated = customer_ticket_bill_class.generate_credit_note_ticket(
                        customer_rut=dte.rut,
                        code=code,
                        dte_type_id=dte.dte_type_id
                    )
                    
                    if folio_generated is None:
                        error_msg = f"Error al generar NC para folio {folio}: LibreDTE retornó None"
                        print(f"  ✗✗✗ {error_msg}")
                        errors.append(error_msg)
                        continue
                    
                    print(f"  ✓✓✓ NC CREADA EXITOSAMENTE ✓✓✓")
                    print(f"  📋 Folio NC generado: {folio_generated}")
                    print(f"  📋 Folio original: {folio}")
                    print(f"  📋 RUT: {dte.rut}")
                    
                    # Actualizar nc=1 en dtes_repetidos
                    update_query = text("""
                        UPDATE dtes_repetidos 
                        SET nc = 1 
                        WHERE folio = :folio AND dte_type_id = :dte_type_id
                    """)
                    self.db.execute(update_query, {
                        "folio": folio,
                        "dte_type_id": dte.dte_type_id
                    })
                    self.db.commit()
                    
                    print(f"  ✓ Actualizado nc=1 en dtes_repetidos")
                    
                    nc_created_count += 1
                    
                except Exception as e:
                    error_msg = f"Error al procesar folio {folio}: {str(e)}"
                    print(f"  ✗ {error_msg}")
                    errors.append(error_msg)
                    self.db.rollback()
                    continue
            
            print(f"\n{'='*80}")
            print(f"✅ PROCESO COMPLETADO")
            print(f"{'='*80}")
            print(f"Total folios procesados: {len(folio_list)}")
            print(f"NCs creadas: {nc_created_count}")
            print(f"Errores: {len(errors)}")
            
            return {
                "status": "success",
                "message": f"Proceso completado: {nc_created_count} NCs creadas",
                "total_folios": len(folio_list),
                "nc_created": nc_created_count,
                "errors": errors
            }
            
        except Exception as e:
            self.db.rollback()
            return {
                "status": "error",
                "message": f"Error al crear NCs: {str(e)}",
                "nc_created": 0,
                "errors": [str(e)]
            }

    def dtes_create_nc(self, rol_id=1):
        """
        Crea notas de crédito (NC) para DTEs repetidos llamando al endpoint de LibreDTE.
        Lógica:
        - Consulta registros de dtes_repetidos donde nc=0
        - Agrupa por razon_social
        - Si hay al menos 1 con existencia=1 y al menos 1 con existencia=0:
          * Obtiene datos del DTE con existencia=1 de la tabla dtes
          * Genera NC a través de LibreDTE usando el folio del registro con existencia=0
        - Marca nc=1 en dtes_repetidos después de crear cada NC exitosamente
        """
        try:
            print("\n=== INICIANDO CREACIÓN DE NOTAS DE CRÉDITO VÍA LIBREDTE ===")
            
            # PRODUCCIÓN: Consultar TODOS los registros con nc=0
            print("🚀 Consultando clientes con mezcla de existencias...")
            result = self.db.execute(text(
                "SELECT id, folio, razon_social, dte_type_id, pagado, existencia "
                "FROM dtes_repetidos "
                "WHERE nc = 0 AND existencia IS NOT NULL "
                "ORDER BY razon_social, folio"
            ))
            
            records = result.fetchall()
            
            if not records:
                print("No hay registros para procesar")
                return {
                    "status": "success",
                    "message": "No hay registros pendientes de NC",
                    "nc_created": 0
                }
            
            print(f"Total de registros para analizar: {len(records)}")
            
            # Agrupar por razon_social
            grouped = {}
            for record in records:
                record_id, folio, razon_social, dte_type_id, pagado, existencia = record
                
                if razon_social not in grouped:
                    grouped[razon_social] = []
                
                grouped[razon_social].append({
                    'id': record_id,
                    'folio': folio,
                    'dte_type_id': dte_type_id,
                    'pagado': pagado,
                    'existencia': existencia
                })
            
            # Filtrar solo grupos que:
            # 1. Tienen mezcla (existencia=1 Y existencia=0)
            # 2. TODOS los registros tienen nc=0 (si alguno tiene nc=1, se descarta el grupo completo)
            print("\n🔍 Filtrando grupos donde TODOS los registros tienen nc=0...")
            
            # Primero, obtener todos los registros del mismo razon_social (incluyendo los que tienen nc=1)
            all_records_check = self.db.execute(text(
                "SELECT razon_social, COUNT(*) as total, SUM(CASE WHEN nc = 1 THEN 1 ELSE 0 END) as con_nc_1 "
                "FROM dtes_repetidos "
                "WHERE existencia IS NOT NULL "
                "GROUP BY razon_social"
            )).fetchall()
            
            # Crear set de clientes que tienen al menos un registro con nc=1
            clientes_con_nc_1 = set()
            for check_record in all_records_check:
                razon_social_check, total, con_nc_1 = check_record
                if con_nc_1 > 0:
                    clientes_con_nc_1.add(razon_social_check)
                    print(f"  ⏭️ Excluido: {razon_social_check} (tiene {con_nc_1} registro(s) con nc=1)")
            
            # Filtrar grupos
            filtered_grouped = {}
            for razon_social, group_records in grouped.items():
                # Excluir si el cliente tiene algún registro con nc=1
                if razon_social in clientes_con_nc_1:
                    continue
                
                has_existencia_1 = any(r['existencia'] == 1 for r in group_records)
                has_existencia_0 = any(r['existencia'] == 0 for r in group_records)
                
                if has_existencia_1 and has_existencia_0:
                    filtered_grouped[razon_social] = group_records
            
            grouped = filtered_grouped
            
            print(f"\n📊 RESUMEN DE CLIENTES CON MEZCLA DE EXISTENCIAS:")
            print(f"Total de grupos encontrados: {len(grouped)}")
            print("=" * 80)
            
            # Mostrar detalles de cada cliente
            for razon_social, group_records in grouped.items():
                existencia_1_records = [r for r in group_records if r['existencia'] == 1]
                existencia_0_records = [r for r in group_records if r['existencia'] == 0]
                
                # Obtener RUT del primer registro con existencia=1
                reference_folio = existencia_1_records[0]['folio']
                reference_dte_type_id = existencia_1_records[0]['dte_type_id']
                reference_dte = self.db.query(DteModel).filter(
                    DteModel.folio == reference_folio,
                    DteModel.dte_type_id == reference_dte_type_id
                ).first()
                
                rut = reference_dte.rut if reference_dte else "NO ENCONTRADO"
                
                print(f"\n👤 CLIENTE: {razon_social}")
                print(f"   RUT: {rut}")
                print(f"   Total registros: {len(group_records)}")
                print(f"   Con existencia=1: {len(existencia_1_records)} (folios: {[r['folio'] for r in existencia_1_records]})")
                print(f"   Con existencia=0: {len(existencia_0_records)} (folios: {[r['folio'] for r in existencia_0_records]})")
                print(f"   NCs a crear: {len(existencia_0_records)}")
            
            print("\n" + "=" * 80)
            print(f"💡 Total de NCs que se crearán: {sum(len([r for r in g if r['existencia'] == 0]) for g in grouped.values())}")
            print("=" * 80)
            
            import sys
            
            print("\n" + "🚀" * 40)
            print("🚀🚀🚀 INICIANDO GENERACIÓN DE NOTAS DE CRÉDITO 🚀🚀🚀")
            print("🚀" * 40 + "\n")
            sys.stdout.flush()
            
            nc_created_count = 0
            errors = []
            customer_ticket_bill_class = CustomerTicketBillClass(self.db)
            
            print(f"DEBUG: Cantidad de grupos a procesar: {len(grouped)}")
            print(f"DEBUG: grouped.items() tiene {len(list(grouped.items()))} elementos")
            sys.stdout.flush()
            
            # Procesar cada grupo
            iteration = 0
            for razon_social, group_records in grouped.items():
                iteration += 1
                print(f"\n{'='*80}")
                print(f"ITERACIÓN {iteration}/{len(grouped)}")
                print(f"{'='*80}")
                print(f"--- Procesando: {razon_social} ({len(group_records)} registros) ---")
                print(f"DEBUG: Tipo de group_records: {type(group_records)}")
                print(f"DEBUG: Contenido: {group_records}")
                sys.stdout.flush()
                
                # Filtrar registros por existencia
                existencia_1_records = [r for r in group_records if r['existencia'] == 1]
                existencia_0_records = [r for r in group_records if r['existencia'] == 0]
                
                # Verificar condiciones para crear NC
                if len(existencia_1_records) == 0:
                    # ESCENARIO 2 CRÍTICO: Todos tienen existencia=0
                    print(f"  ⚠️⚠️⚠️ ESCENARIO 2 DETECTADO - TODOS LOS REGISTROS CON EXISTENCIA=0 ⚠️⚠️⚠️")
                    print(f"  ❌ CLIENTE: {razon_social}")
                    print(f"  ❌ TOTAL REGISTROS: {len(group_records)}")
                    print(f"  ❌ FOLIOS SIN EXISTENCIA: {[r['folio'] for r in existencia_0_records]}")
                    errors.append(f"ESCENARIO 2 CRÍTICO: {razon_social} - Todos los {len(existencia_0_records)} registros tienen existencia=0")
                    continue
                
                if len(existencia_0_records) == 0:
                    print(f"  ℹ️ Todos los registros tienen existencia=1, no se crearán NC")
                    continue
                
                print(f"  Encontrados {len(existencia_0_records)} registros con existencia=0 y {len(existencia_1_records)} con existencia=1")
                
                # Obtener datos del primer registro con existencia=1
                reference_record = existencia_1_records[0]
                reference_folio = reference_record['folio']
                reference_dte_type_id = reference_record['dte_type_id']
                
                print(f"  Usando como referencia: folio {reference_folio}, tipo {reference_dte_type_id}")
                
                # Buscar el DTE de referencia en la tabla dtes
                reference_dte = self.db.query(DteModel).filter(
                    DteModel.folio == reference_folio,
                    DteModel.dte_type_id == reference_dte_type_id
                ).first()
                
                if not reference_dte:
                    error_msg = f"No se encontró DTE de referencia con folio {reference_folio} tipo {reference_dte_type_id}"
                    print(f"  ✗ {error_msg}")
                    errors.append(error_msg)
                    continue
                
                print(f"  DTE de referencia encontrado: RUT={reference_dte.rut}, Total={reference_dte.total}, Branch={reference_dte.branch_office_id}")
                
                # Obtener datos del cliente
                customer = CustomerClass(self.db).get_by_rut(reference_dte.rut)
                
                try:
                    customer_data = json.loads(customer)
                    if not isinstance(customer_data, dict) or 'customer_data' not in customer_data:
                        error_msg = f"Error: Invalid customer data format for RUT {reference_dte.rut}"
                        print(f"  ✗ {error_msg}")
                        errors.append(error_msg)
                        continue
                except json.JSONDecodeError as e:
                    error_msg = f"Error: Invalid JSON from customer lookup for RUT {reference_dte.rut}: {customer}"
                    print(f"  ✗ {error_msg}")
                    errors.append(error_msg)
                    continue
                
                # Crear NC para cada registro con existencia=0
                for record in existencia_0_records:
                    folio_nc = record['folio']
                    record_id = record['id']
                    dte_type_id_nc = record['dte_type_id']
                    
                    print(f"  Creando NC vía LibreDTE para folio {folio_nc} (tipo {dte_type_id_nc})...")
                    
                    try:
                        # Obtener fecha del DTE de referencia
                        dte_date = reference_dte.added_date.strftime('%Y-%m-%d') if reference_dte.added_date else datetime.now().strftime('%Y-%m-%d')
                        
                        # Paso 1: Pre-generar (emitir) la NC
                        print(f"    Paso 1: Pre-generando NC (emitir)...")
                        code = customer_ticket_bill_class.pre_generate_credit_note_ticket(
                            customer_data=customer_data,
                            dte_type_id=dte_type_id_nc,  # Tipo del DTE original (33 o 39)
                            folio=folio_nc,  # Folio que NO existe en dtes (existencia=0)
                            cash_amount=reference_dte.cash_amount,
                            added_date=dte_date
                        )
                        
                        if code is None:
                            error_msg = f"Error al pre-generar NC para folio {folio_nc}: code es None"
                            print(f"    ✗ {error_msg}")
                            errors.append(error_msg)
                            continue
                        
                        if code == 402:
                            error_msg = f"LibreDTE payment required para folio {folio_nc}"
                            print(f"    ✗ {error_msg}")
                            errors.append(error_msg)
                            continue
                        
                        print(f"    ✓ Code obtenido: {code}")
                        
                        # Paso 2: Generar (obtener folio de LibreDTE)
                        print(f"    Paso 2: Generando NC con LibreDTE (obtener folio)...")
                        print(f"       RUT: {reference_dte.rut}")
                        print(f"       Code: {code}")
                        print(f"       DTE Type: {dte_type_id_nc}")
                        
                        folio_generated = customer_ticket_bill_class.generate_credit_note_ticket(
                            customer_rut=reference_dte.rut,
                            code=code,
                            dte_type_id=dte_type_id_nc
                        )
                        
                        print(f"       Respuesta de LibreDTE: {folio_generated}")
                        
                        if folio_generated is None:
                            error_msg = f"Error al generar NC para folio {folio_nc}: LibreDTE retornó None"
                            print(f"    ✗✗✗ {error_msg}")
                            errors.append(error_msg)
                            continue
                        
                        print(f"    ✓✓✓ NC CREADA EXITOSAMENTE EN LIBREDTE ✓✓✓")
                        print(f"    📋 FOLIO NC GENERADO POR LIBREDTE: {folio_generated}")
                        print(f"    📋 FOLIO DE REFERENCIA (documento anulado): {folio_nc}")
                        print(f"    📋 CLIENTE: {razon_social}")
                        print(f"    📋 RUT: {reference_dte.rut}")
                        
                        # Actualizar el campo nc a 1 en dtes_repetidos
                        print(f"    Actualizando nc=1 en dtes_repetidos...")
                        update_sql = text(f"UPDATE dtes_repetidos SET nc = 1 WHERE id = {record_id}")
                        self.db.execute(update_sql)
                        self.db.commit()
                        print(f"    ✓ Marcado nc=1 en dtes_repetidos (id={record_id})")
                        
                        nc_created_count += 1
                        
                    except Exception as e:
                        self.db.rollback()
                        error_msg = f"Excepción al procesar folio {folio_nc}: {str(e)}"
                        print(f"    ✗ {error_msg}")
                        errors.append(error_msg)
                        continue
            
            print(f"\n=== FINALIZACIÓN ===")
            print(f"Total de NC creadas: {nc_created_count}")
            if errors:
                print(f"Errores encontrados: {len(errors)}")
            
            return {
                "status": "success",
                "nc_created": nc_created_count,
                "errors": errors if errors else None,
                "total_groups": len(grouped)
            }
            
        except Exception as e:
            self.db.rollback()
            error_msg = f"Error inesperado: {str(e)}"
            print(f"✗ {error_msg}")
            return {
                "status": "error",
                "message": error_msg,
                "nc_created": 0
            }

    def get_dtes_by_date_range(self, fecha_desde: str, fecha_hasta: str):
        """
        Busca DTEs emitidos en LibreDTE por rango de fechas y los guarda directamente en la tabla dtes2.
        No hace comparaciones, simplemente guarda todos los DTEs encontrados.
        """
        try:
            issuer = "76063822"
            url = f"https://libredte.cl/api/dte/dte_emitidos/buscar/{issuer}"
            token = "JXou3uyrc7sNnP2ewOCX38tWZ6BTm4D1"

            headers = {
                'Accept': 'application/json',
                'Authorization': f'Bearer {token}',
                'Content-Type': 'application/json'
            }

            # Construir payload con filtros de fecha
            payload = {
                "cedido": None,
                "dte": None,
                "fecha": None,
                "folio": None,
                "periodo": None,
                "razon_social": None,
                "receptor": None,
                "receptor_evento": None,
                "sucursal_sii": None,
                "total": None,
                "total_desde": None,
                "total_hasta": None,
                "usuario": None,
                "fecha_desde": fecha_desde,
                "fecha_hasta": fecha_hasta
            }

            print(f"🔍 Consultando LibreDTE: {url}")
            print(f"📅 Rango de fechas: {fecha_desde} a {fecha_hasta}")

            response = requests.post(url, headers=headers, json=payload, timeout=30)

            if response.status_code != 200:
                error_message = f"Error al consultar LibreDTE: Status {response.status_code}"
                try:
                    error_detail = response.json()
                    error_message += f" - {error_detail}"
                except Exception:
                    error_message += f" - {response.text}"

                return {
                    "status": "error",
                    "message": error_message,
                    "status_code": response.status_code
                }

            data = response.json()

            if not isinstance(data, list):
                return {
                    "status": "error",
                    "message": f"Respuesta inesperada de LibreDTE: {type(data).__name__}",
                    "data": data
                }

            # Filtrar DTEs válidos (receptor distinto de 66666666)
            filtered_data = [
                dte for dte in data
                if dte.get("receptor") != 66666666
            ]

            helper = HelperClass()
            saved_count = 0
            error_count = 0
            errors = []

            print(f"📊 Total de DTEs encontrados: {len(filtered_data)}")
            print(f"💾 Iniciando guardado en dtes2...")

            for dte in filtered_data:
                try:
                    folio = dte.get("folio")
                    dte_type_id = dte.get("dte")
                    fecha = dte.get("fecha")
                    receptor = dte.get("receptor")
                    total = dte.get("total", 0)
                    razon_social = dte.get("razon_social", "")
                    sucursal_sii = dte.get("sucursal_sii")  # Código de sucursal de LibreDTE

                    if not fecha or not receptor or not dte_type_id or not folio:
                        continue

                    # Calcular período YYYY-MM
                    period = fecha[:7]

                    # Construir RUT con dígito verificador y formatear con ceros a la izquierda
                    try:
                        numeric_rut = str(receptor)
                        verificator_digit = HelperClass.verificator_digit(numeric_rut)
                        # Formatear RUT con ceros a la izquierda (8 dígitos)
                        numeric_rut_formatted = numeric_rut.zfill(8)
                        full_rut = f"{numeric_rut_formatted}-{verificator_digit}"
                    except Exception as e:
                        print(f"⚠️ Error calculando RUT para receptor {receptor}: {str(e)}")
                        continue

                    # Buscar branch_office_id usando sucursal_sii (dte_code)
                    branch_office_id = None
                    if sucursal_sii:
                        branch_office = self.db.query(BranchOfficeModel).filter(
                            BranchOfficeModel.dte_code == sucursal_sii
                        ).first()
                        if branch_office:
                            branch_office_id = branch_office.id

                    # Verificar si ya existe este DTE en dtes2 (evitar duplicados)
                    existing = self.db.query(Dte2Model).filter(
                        Dte2Model.folio == folio,
                        Dte2Model.rut == full_rut,
                        Dte2Model.dte_type_id == dte_type_id,
                        Dte2Model.period == period
                    ).first()

                    if existing:
                        continue  # Ya existe, saltar

                    # Crear nuevo registro en dtes2
                    new_dte = Dte2Model()
                    new_dte.folio = folio
                    new_dte.dte_type_id = dte_type_id
                    new_dte.rut = full_rut
                    new_dte.period = period
                    new_dte.total = total
                    new_dte.dte_version_id = 1  # Asumir versión 1
                    new_dte.cashier_id = 0  # Establecer cashier_id = 0
                    new_dte.branch_office_id = branch_office_id  # Asignar branch_office_id si se encontró
                    new_dte.added_date = datetime.strptime(fecha, '%Y-%m-%d') if fecha else datetime.now()
                    new_dte.updated_date = datetime.now()
                    
                    # Campos opcionales que pueden venir de LibreDTE
                    new_dte.comment = razon_social if razon_social else None
                    
                    # Calcular subtotal y tax si es necesario (asumiendo IVA 19%)
                    if dte_type_id in [33, 39]:  # Facturas y boletas con IVA
                        new_dte.subtotal = int(total / 1.19) if total else 0
                        new_dte.tax = total - new_dte.subtotal if total else 0
                    else:
                        new_dte.subtotal = total if total else 0
                        new_dte.tax = 0

                    self.db.add(new_dte)
                    saved_count += 1

                    # Commit cada 50 registros para mejor performance
                    if saved_count % 50 == 0:
                        self.db.commit()
                        print(f"💾 Guardados {saved_count} DTEs...")

                except Exception as e:
                    error_count += 1
                    error_msg = f"Error guardando DTE folio {folio}: {str(e)}"
                    errors.append(error_msg)
                    print(f"❌ {error_msg}")
                    self.db.rollback()
                    continue

            # Commit final
            try:
                self.db.commit()
                print(f"✅ Guardado completado: {saved_count} DTEs guardados")
            except Exception as e:
                self.db.rollback()
                return {
                    "status": "error",
                    "message": f"Error en commit final: {str(e)}"
                }

            return {
                "status": "success",
                "total_dtes_from_libredte": len(filtered_data),
                "saved_count": saved_count,
                "error_count": error_count,
                "fecha_desde": fecha_desde,
                "fecha_hasta": fecha_hasta,
                "errors": errors if errors else None,
                "message": f"Se guardaron {saved_count} DTEs en dtes2"
            }

        except requests.exceptions.RequestException as e:
            return {
                "status": "error",
                "message": f"Error de conexión con LibreDTE: {str(e)}"
            }
        except ValueError as e:
            return {
                "status": "error",
                "message": f"Formato de fecha inválido. Use formato YYYY-MM-DD: {str(e)}"
            }
        except Exception as e:
            error_message = str(e)
            return {
                "status": "error",
                "message": f"Error al buscar y guardar DTEs: {error_message}"
            }

    def normalize_rut_for_comparison(self, rut):
        """
        Normaliza el RUT para comparación, extrayendo solo la parte numérica y el dígito verificador.
        Elimina ceros a la izquierda y convierte 'k'/'K' a mayúscula para comparación consistente.
        Ejemplo: "010259441-K" -> "10259441-K", "10259441-k" -> "10259441-K", "10259441-K" -> "10259441-K"
        """
        if not rut:
            return None
        try:
            rut_str = str(rut).strip()
            if not rut_str:
                return None
                
            # Separar número y dígito verificador
            if '-' in rut_str:
                parts = rut_str.split('-')
                if len(parts) != 2:
                    return rut_str
                numeric_part = parts[0].lstrip('0') or '0'  # Eliminar ceros a la izquierda, pero mantener '0' si todo es cero
                dv = parts[1].strip().upper()  # Dígito verificador en mayúscula (k -> K)
                return f"{numeric_part}-{dv}"
            else:
                # Si no tiene guion, intentar extraer el último carácter como DV
                if len(rut_str) > 1:
                    numeric_part = rut_str[:-1].lstrip('0') or '0'
                    dv = rut_str[-1].upper()  # Convertir k a K
                    return f"{numeric_part}-{dv}"
                return rut_str.upper() if rut_str else None
        except Exception as e:
            # Si hay error, retornar el RUT original en mayúscula
            return str(rut).upper() if rut else None

    def compare_dtes_with_dtes2(self, period: str = "2026-01"):
        """
        Compara los DTEs de la tabla dtes con los de dtes2 para un período específico.
        Normaliza los RUTs antes de comparar para evitar diferencias por formato.
        
        Args:
            period: Período en formato YYYY-MM (ejemplo: "2026-01")
        
        Returns:
            Diccionario con la comparación de ambas tablas
        """
        try:
            # Obtener DTEs de la tabla dtes para el período
            dtes_from_dtes = self.db.query(DteModel).filter(
                DteModel.period == period
            ).all()
            
            # Obtener DTEs de la tabla dtes2 para el período
            dtes_from_dtes2 = self.db.query(Dte2Model).filter(
                Dte2Model.period == period
            ).all()
            
            # Crear sets para comparación rápida usando (folio, rut_normalizado, dte_type_id)
            # Normalizar RUTs antes de comparar
            dtes_set = {
                (dte.folio, self.normalize_rut_for_comparison(dte.rut), dte.dte_type_id) 
                for dte in dtes_from_dtes
                if dte.rut  # Solo incluir si tiene RUT
            }
            
            dtes2_set = {
                (dte.folio, self.normalize_rut_for_comparison(dte.rut), dte.dte_type_id) 
                for dte in dtes_from_dtes2
                if dte.rut  # Solo incluir si tiene RUT
            }
            
            # DTEs que están en dtes pero NO en dtes2
            only_in_dtes = dtes_set - dtes2_set
            
            # DTEs que están en dtes2 pero NO en dtes
            only_in_dtes2 = dtes2_set - dtes_set
            
            # DTEs que están en ambas tablas
            in_both = dtes_set & dtes2_set
            
            # Obtener detalles de los DTEs que solo están en dtes
            only_in_dtes_details = []
            for folio, rut_normalized, dte_type_id in only_in_dtes:
                # Buscar usando RUT normalizado para comparación
                dte = next((
                    d for d in dtes_from_dtes 
                    if d.folio == folio 
                    and self.normalize_rut_for_comparison(d.rut) == rut_normalized 
                    and d.dte_type_id == dte_type_id
                ), None)
                if dte:
                    only_in_dtes_details.append({
                        "id": dte.id,
                        "folio": dte.folio,
                        "rut": dte.rut,
                        "rut_normalized": rut_normalized,  # Mostrar RUT normalizado usado en comparación
                        "dte_type_id": dte.dte_type_id,
                        "total": dte.total,
                        "branch_office_id": dte.branch_office_id,
                        "period": dte.period,
                        "added_date": dte.added_date.strftime('%Y-%m-%d %H:%M:%S') if dte.added_date else None
                    })
            
            # Obtener detalles de los DTEs que solo están en dtes2
            only_in_dtes2_details = []
            for folio, rut_normalized, dte_type_id in only_in_dtes2:
                # Buscar usando RUT normalizado para comparación
                dte = next((
                    d for d in dtes_from_dtes2 
                    if d.folio == folio 
                    and self.normalize_rut_for_comparison(d.rut) == rut_normalized 
                    and d.dte_type_id == dte_type_id
                ), None)
                if dte:
                    only_in_dtes2_details.append({
                        "id": dte.id,
                        "folio": dte.folio,
                        "rut": dte.rut,
                        "rut_normalized": rut_normalized,  # Mostrar RUT normalizado usado en comparación
                        "dte_type_id": dte.dte_type_id,
                        "total": dte.total,
                        "branch_office_id": dte.branch_office_id,
                        "period": dte.period,
                        "added_date": dte.added_date.strftime('%Y-%m-%d %H:%M:%S') if dte.added_date else None
                    })
            
            return {
                "status": "success",
                "period": period,
                "summary": {
                    "total_in_dtes": len(dtes_from_dtes),
                    "total_in_dtes2": len(dtes_from_dtes2),
                    "only_in_dtes": len(only_in_dtes),
                    "only_in_dtes2": len(only_in_dtes2),  # DTEs en dtes2 que NO están en dtes
                    "in_both": len(in_both)
                },
                "dtes_only_in_dtes2": only_in_dtes2_details,  # Lista de DTEs que están en dtes2 pero NO en dtes
                "only_in_dtes": only_in_dtes_details,  # DTEs que están en dtes pero NO en dtes2
                "message": f"Comparación completada para período {period}. Se encontraron {len(only_in_dtes2)} DTEs en dtes2 que NO existen en dtes."
            }
            
        except Exception as e:
            error_message = str(e)
            return {
                "status": "error",
                "message": f"Error al comparar DTEs: {error_message}"
            }

        except requests.exceptions.RequestException as e:
            return {
                "status": "error",
                "message": f"Error de conexión con LibreDTE: {str(e)}"
            }
        except ValueError as e:
            return {
                "status": "error",
                "message": f"Formato de fecha inválido. Use formato YYYY-MM-DD: {str(e)}"
            }
        except Exception as e:
            error_message = str(e)
            return {
                "status": "error",
                "message": f"Error al buscar DTEs en LibreDTE: {error_message}"
            }

    def save_dtes2_to_dtes(self, period: str = "2026-01"):
        """
        Guarda los DTEs que están en dtes2 pero NO en dtes directamente en la tabla dtes.
        Los DTEs se guardan con:
        - comment: en blanco
        - expense_type_id: 25
        - chip_id: 0
        - status_id: 4
        - Todos los demás valores se copian de dtes2
        
        Args:
            period: Período en formato YYYY-MM (ejemplo: "2026-01")
        
        Returns:
            Diccionario con el resultado de la operación
        """
        try:
            # Obtener DTEs de la tabla dtes para el período
            dtes_from_dtes = self.db.query(DteModel).filter(
                DteModel.period == period
            ).all()
            
            # Obtener DTEs de la tabla dtes2 para el período
            dtes_from_dtes2 = self.db.query(Dte2Model).filter(
                Dte2Model.period == period
            ).all()
            
            # Crear sets para comparación rápida usando (folio, rut_normalizado, dte_type_id)
            dtes_set = {
                (dte.folio, self.normalize_rut_for_comparison(dte.rut), dte.dte_type_id) 
                for dte in dtes_from_dtes
                if dte.rut  # Solo incluir si tiene RUT
            }
            
            dtes2_set = {
                (dte.folio, self.normalize_rut_for_comparison(dte.rut), dte.dte_type_id) 
                for dte in dtes_from_dtes2
                if dte.rut  # Solo incluir si tiene RUT
            }
            
            # DTEs que están en dtes2 pero NO en dtes
            only_in_dtes2 = dtes2_set - dtes_set
            
            # Obtener los DTEs completos de dtes2 que no están en dtes
            dtes_to_save = []
            for folio, rut_normalized, dte_type_id in only_in_dtes2:
                dte2 = next((
                    d for d in dtes_from_dtes2 
                    if d.folio == folio 
                    and self.normalize_rut_for_comparison(d.rut) == rut_normalized 
                    and d.dte_type_id == dte_type_id
                ), None)
                if dte2:
                    dtes_to_save.append(dte2)
            
            # Guardar cada DTE en la tabla dtes
            saved_count = 0
            errors = []
            
            for dte2 in dtes_to_save:
                try:
                    # Crear nuevo DTE en la tabla dtes
                    new_dte = DteModel(
                        branch_office_id=dte2.branch_office_id,
                        dte_version_id=dte2.dte_version_id,
                        cashier_id=dte2.cashier_id,
                        dte_type_id=dte2.dte_type_id,
                        chip_id=0,  # Valor fijo
                        status_id=4,  # Valor fijo
                        expense_type_id=25,  # Valor fijo
                        payment_type_id=dte2.payment_type_id,
                        reason_id=dte2.reason_id,
                        payment_date=dte2.payment_date,
                        rut=dte2.rut,
                        folio=dte2.folio,
                        denied_folio=dte2.denied_folio,
                        cash_amount=dte2.cash_amount,
                        card_amount=dte2.card_amount,
                        subtotal=dte2.subtotal,
                        tax=dte2.tax,
                        discount=dte2.discount,
                        payment_amount=dte2.payment_amount,
                        total=dte2.total,
                        ticket_serial_number=dte2.ticket_serial_number,
                        ticket_hour=dte2.ticket_hour,
                        ticket_transaction_number=dte2.ticket_transaction_number,
                        ticket_dispenser_number=dte2.ticket_dispenser_number,
                        ticket_number=dte2.ticket_number,
                        ticket_station_number=dte2.ticket_station_number,
                        ticket_sa=dte2.ticket_sa,
                        ticket_correlative=dte2.ticket_correlative,
                        entrance_hour=dte2.entrance_hour,
                        exit_hour=dte2.exit_hour,
                        period=dte2.period,
                        comment="",  # En blanco
                        payment_comment=dte2.payment_comment,
                        payment_number=dte2.payment_number,
                        support=dte2.support,
                        added_date=dte2.added_date if dte2.added_date else datetime.now(),
                        updated_date=datetime.now()
                    )
                    
                    self.db.add(new_dte)
                    saved_count += 1
                    
                    # Commit cada 50 registros para mejor rendimiento
                    if saved_count % 50 == 0:
                        self.db.commit()
                        
                except Exception as e:
                    errors.append({
                        "folio": dte2.folio,
                        "rut": dte2.rut,
                        "error": str(e)
                    })
            
            # Commit final para los registros restantes
            self.db.commit()
            
            return {
                "status": "success",
                "period": period,
                "saved_count": saved_count,
                "total_found": len(only_in_dtes2),
                "errors": errors if errors else None,
                "message": f"Se guardaron {saved_count} DTEs de dtes2 en dtes para el período {period}."
            }
            
        except Exception as e:
            self.db.rollback()
            error_message = str(e)
            return {
                "status": "error",
                "message": f"Error al guardar DTEs: {error_message}"
            }

    def get_dtes_without_customer(self, period: str = "2026-01"):
        """
        Busca los DTEs del período especificado que NO tienen un cliente asociado en la tabla customers.
        Compara los RUTs normalizados para evitar diferencias por formato.
        
        Args:
            period: Período en formato YYYY-MM (ejemplo: "2026-01")
        
        Returns:
            Diccionario con la lista de DTEs sin cliente asociado
        """
        try:
            # Obtener todos los DTEs del período
            dtes = self.db.query(DteModel).filter(
                DteModel.period == period,
                DteModel.rut.isnot(None),  # Solo DTEs con RUT
                DteModel.rut != ""  # RUT no vacío
            ).all()
            
            # Obtener todos los RUTs de customers normalizados
            customers = self.db.query(CustomerModel.rut).filter(
                CustomerModel.rut.isnot(None),
                CustomerModel.rut != ""
            ).all()
            
            # Crear un set de RUTs normalizados de customers para búsqueda rápida
            customer_ruts_normalized = set()
            for customer in customers:
                normalized_rut = self.normalize_rut_for_comparison(customer.rut)
                if normalized_rut:
                    customer_ruts_normalized.add(normalized_rut)
            
            # Filtrar DTEs que no tienen cliente asociado
            dtes_without_customer = []
            for dte in dtes:
                dte_rut_normalized = self.normalize_rut_for_comparison(dte.rut)
                if dte_rut_normalized and dte_rut_normalized not in customer_ruts_normalized:
                    dtes_without_customer.append({
                        "id": dte.id,
                        "folio": dte.folio,
                        "rut": dte.rut,
                        "rut_normalized": dte_rut_normalized,
                        "dte_type_id": dte.dte_type_id,
                        "total": dte.total,
                        "branch_office_id": dte.branch_office_id,
                        "period": dte.period,
                        "added_date": dte.added_date.strftime('%Y-%m-%d %H:%M:%S') if dte.added_date else None,
                        "status_id": dte.status_id,
                        "expense_type_id": dte.expense_type_id
                    })
            
            return {
                "status": "success",
                "period": period,
                "total_dtes": len(dtes),
                "dtes_without_customer_count": len(dtes_without_customer),
                "dtes_without_customer": dtes_without_customer,
                "message": f"Se encontraron {len(dtes_without_customer)} DTEs sin cliente asociado para el período {period}."
            }
            
        except Exception as e:
            error_message = str(e)
            return {
                "status": "error",
                "message": f"Error al buscar DTEs sin cliente: {error_message}"
            }

    def search_emitted_dtes(self, fecha_desde: str = None):
        """
        Busca DTEs emitidos en LibreDTE filtrando por fecha_desde
        """
        try:
            issuer = "76063822"
            url = f"https://libredte.cl/api/dte/dte_emitidos/buscar/{issuer}"
            token = "JXou3uyrc7sNnP2ewOCX38tWZ6BTm4D1"
            
            headers = {
                'Accept': 'application/json',
                'Authorization': f'Bearer {token}',
                'Content-Type': 'application/json'
            }
            
            # Construir payload con valores en duro y filtros opcionales
            payload = {
                "cedido": None,
                "dte": None,
                "fecha": None,
                "folio": None,
                "periodo": None,
                "razon_social": None,
                "receptor": None,
                "receptor_evento": None,
                "sucursal_sii": None,
                "total": None,
                "total_desde": None,
                "total_hasta": None,
                "usuario": None
            }
            
            # Agregar filtro de fecha si se proporciona
            if fecha_desde:
                payload["fecha_desde"] = fecha_desde
            
            print(f"Consultando LibreDTE: {url}")
            print(f"Payload: {json.dumps(payload, indent=2)}")
            
            response = requests.post(url, headers=headers, json=payload)
            
            if response.status_code == 200:
                data = response.json()
                
                # Filtrar DTEs que tengan receptor diferente de 66666666
                if isinstance(data, list):
                    filtered_data = [dte for dte in data if dte.get("receptor") != 66666666]
                    
                    # Buscar razones sociales repetidas
                    razon_social_count = {}
                    for dte in filtered_data:
                        razon_social = dte.get("razon_social")
                        if razon_social:
                            if razon_social in razon_social_count:
                                razon_social_count[razon_social].append(dte)
                            else:
                                razon_social_count[razon_social] = [dte]
                    
                    # Filtrar solo las que están repetidas (más de una vez)
                    repeated_razon_social = {
                        razon_social: dtes 
                        for razon_social, dtes in razon_social_count.items() 
                        if len(dtes) > 1
                    }
                    
                    # Insertar cada DTE repetido en la tabla dtes_repetidos
                    inserted_count = 0
                    errors = []
                    
                    print(f"\n=== INICIANDO INSERCIÓN DE DTES REPETIDOS ===")
                    print(f"Total de razones sociales repetidas: {len(repeated_razon_social)}")
                    
                    for razon_social, dtes_list in repeated_razon_social.items():
                        print(f"\nProcesando razon_social: {razon_social} ({len(dtes_list)} DTEs)")
                        for dte in dtes_list:
                            folio = dte.get("folio")
                            dte_type_id = dte.get("dte")  # 33 o 39
                            
                            # Validar y convertir dte_type_id a int
                            print(f"  DEBUG: folio={folio}, dte_type_id={dte_type_id}, tipo={type(dte_type_id)}")
                            
                            if dte_type_id is None or dte_type_id == '':
                                print(f"  ⚠ dte_type_id es NULL o vacío para folio {folio}")
                                continue
                            
                            try:
                                dte_type_id = int(dte_type_id)
                            except (ValueError, TypeError) as conv_error:
                                print(f"  ✗ Error al convertir dte_type_id a int: {conv_error}")
                                continue
                            
                            # Escapar comillas simples en razon_social
                            razon_social_escaped = razon_social.replace("'", "''")
                            
                            try:
                                sql = text(f"INSERT INTO dtes_repetidos (folio, razon_social, dte_type_id) VALUES ({folio}, '{razon_social_escaped}', {dte_type_id})")
                                self.db.execute(sql)
                                self.db.commit()  # Commit inmediato después de cada INSERT
                                inserted_count += 1
                                print(f"  ✓ Insertado folio {folio} - DTE tipo {dte_type_id}")
                            except Exception as e:
                                self.db.rollback()  # Rollback si falla
                                error_msg = f"Error folio {folio}: {str(e)}"
                                errors.append(error_msg)
                                print(f"  ✗ {error_msg}")
                    
                else:
                    repeated_razon_social = {}
                    inserted_count = 0
                    errors = []
                
                # Verificación final
                print(f"\n=== FINALIZANDO INSERCIÓN ===")
                print(f"Total insertados: {inserted_count}")
                
                if inserted_count > 0:
                    # Verificar que realmente se guardaron
                    print(f"Verificando registros en BD...")
                    result = self.db.execute(text("SELECT COUNT(*) as total FROM dtes_repetidos"))
                    total_en_db = result.fetchone()[0]
                    print(f"✓ Verificación: Total de registros en dtes_repetidos = {total_en_db}")
                
                return {
                    "status": "success",
                    "status_code": response.status_code,
                    "data": repeated_razon_social,
                    "total_repeated": len(repeated_razon_social),
                    "inserted_count": inserted_count,
                    "errors": errors if errors else None
                }
            else:
                return {
                    "status": "error",
                    "status_code": response.status_code,
                    "message": f"Error al consultar LibreDTE: {response.text}",
                    "data": None
                }
                
        except requests.exceptions.RequestException as e:
            return {
                "status": "error",
                "status_code": None,
                "message": f"Error de conexión con LibreDTE: {str(e)}",
                "data": None
            }
        except Exception as e:
            return {
                "status": "error", 
                "status_code": None,
                "message": f"Error inesperado: {str(e)}",
                "data": None
            }

    def check_payments(self):
        """
        Verifica pagos para DTEs tipo 33 (facturas) y 39 (boletas)
        Llama a los métodos check_payments de CustomerBillClass y CustomerTicketClass
        (LibreDTE/webpay) y a check_payments_v2 (Klap). Todo sobre EMITIDAS
        (dte_version_id=1); las recibidas (dte_version_id=2) no se tocan.
        """
        try:
            results = {
                "status": "success",
                "facturas_33": None,
                "boletas_39": None,
                "klap_v2": None,
                "errors": []
            }
            
            # Verificar pagos para facturas (tipo 33)
            try:
                print("📄 Verificando pagos para facturas (tipo 33)...")
                customer_bill_class = CustomerBillClass(self.db)
                results["facturas_33"] = customer_bill_class.check_payments()
                print("✓ Facturas procesadas")
            except Exception as e:
                error_msg = f"Error al verificar facturas: {str(e)}"
                print(f"❌ {error_msg}")
                results["errors"].append(error_msg)
            
            # Verificar pagos para boletas (tipo 39)
            try:
                print("🎫 Verificando pagos para boletas (tipo 39)...")
                customer_ticket_class = CustomerTicketClass(self.db)
                results["boletas_39"] = customer_ticket_class.check_payments()
                print("✓ Boletas procesadas")
            except Exception as e:
                error_msg = f"Error al verificar boletas: {str(e)}"
                print(f"❌ {error_msg}")
                results["errors"].append(error_msg)

            # Verificar pagos Klap (emitidas, dte_version_id=1)
            try:
                print("💳 Verificando pagos Klap (v2)...")
                results["klap_v2"] = self.check_payments_v2()
                print("✓ Pagos Klap procesados")
            except Exception as e:
                error_msg = f"Error al verificar pagos Klap: {str(e)}"
                print(f"❌ {error_msg}")
                results["errors"].append(error_msg)
            
            if results["errors"]:
                any_ok = results["facturas_33"] or results["boletas_39"] or results["klap_v2"]
                results["status"] = "partial_success" if any_ok else "error"
            
            return results
            
        except Exception as e:
            return {
                "status": "error",
                "message": f"Error general en check_payments: {str(e)}",
                "facturas_33": None,
                "boletas_39": None,
                "klap_v2": None,
                "errors": [str(e)]
            }

    def check_payments_v2(self):
        """
        Refresca pagos de DTEs EMITIDAS (dte_version_id=1, boletas 39 y facturas 33) contra Klap.
        Por cada DTE status_id=4 con orden de pago registrada, consulta el estado en Klap;
        si la orden está 'completed', DtePaymentDataClass.record_payment_return marca el DTE
        como pagado (status_id=5), notifica por WhatsApp y sincroniza SimpleFactura.
        """
        import json as _json
        from app.backend.classes.dte_payment_data_class import (
            DtePaymentDataClass,
            approval_code_from_gateway,
        )
        from app.backend.classes.payment_gateway_class import PaymentGatewayClass
        from app.backend.db.models import DtePaymentDataModel

        summary = {
            "status": "success",
            "checked": 0,
            "paid": 0,
            "pending": 0,
            "skipped": 0,
            "synced": 0,
            "details": [],
        }

        # Boletas/facturas EMITIDAS (dte_version_id=1) en status 4 con orden Klap registrada.
        # dte_version_id: 1 = emitida, 2 = recibida. Los pagos aplican solo a emitidas.
        folios_with_orders = {
            row[0]
            for row in self.db.query(DtePaymentDataModel.folio)
            .filter(DtePaymentDataModel.folio.isnot(None))
            .distinct()
            .all()
        }
        dtes = (
            self.db.query(DteModel)
            .filter(DteModel.status_id == 4)
            .filter(DteModel.dte_type_id.in_([39, 33]))
            .filter(DteModel.dte_version_id == 1)
            .filter(DteModel.folio.in_(folios_with_orders))
            .all()
        ) if folios_with_orders else []

        payment_data_class = DtePaymentDataClass(self.db)

        for dte in dtes:
            summary["checked"] += 1
            folio = int(getattr(dte, "folio", 0) or 0)

            # Revisar TODAS las órdenes del folio (no solo la última): puede existir
            # un reintento posterior expirado/rechazado sobre una orden anterior ya pagada.
            payment_rows = (
                self.db.query(DtePaymentDataModel)
                .filter(DtePaymentDataModel.folio == folio)
                .filter(DtePaymentDataModel.order_id.isnot(None))
                .filter(DtePaymentDataModel.reference_id.isnot(None))
                .order_by(DtePaymentDataModel.id.desc())
                .all()
            )
            if not payment_rows:
                summary["skipped"] += 1
                summary["details"].append({
                    "folio": folio,
                    "result": "skipped",
                    "message": "Sin orden de pago Klap registrada",
                })
                continue

            paid = False
            last_status = None
            error_msg = None
            for payment_row in payment_rows:
                try:
                    result = payment_data_class.record_payment_return(
                        payment_row.reference_id,
                        payment_row.order_id,
                        source="check_payments_v2",
                    )
                except Exception as exc:
                    error_msg = str(exc)
                    continue

                if result.get("dte_updated"):
                    paid = True
                    break

                payment_info = result.get("payment_data") or {}
                if isinstance(payment_info, dict) and payment_info.get("payment_status"):
                    last_status = payment_info.get("payment_status")

            if paid:
                summary["paid"] += 1
                summary["details"].append({
                    "folio": folio,
                    "result": "paid",
                    "message": "Pago confirmado en Klap → status 5",
                })
            elif last_status is not None:
                summary["pending"] += 1
                summary["details"].append({
                    "folio": folio,
                    "result": "pending",
                    "message": f"Orden Klap: {last_status}",
                })
            elif error_msg is not None:
                summary["skipped"] += 1
                summary["details"].append({
                    "folio": folio,
                    "result": "error",
                    "message": error_msg,
                })
            else:
                summary["pending"] += 1
                summary["details"].append({
                    "folio": folio,
                    "result": "pending",
                    "message": "Orden Klap: sin pago confirmado",
                })

        # 2º paso: sincronizar approval_code Klap en dtes_payment_data + comment
        # para boletas/facturas v2 ya pagadas (status 5) que aún no lo tengan.
        paid_dtes = (
            self.db.query(DteModel)
            .filter(DteModel.status_id == 5)
            .filter(DteModel.dte_type_id.in_([39, 33]))
            .filter(DteModel.dte_version_id == 1)
            .filter(DteModel.payment_type_id == 2)
            .filter(DteModel.folio.in_(folios_with_orders))
            .all()
        ) if folios_with_orders else []

        for dte in paid_dtes:
            folio = int(getattr(dte, "folio", 0) or 0)
            already_has_comment = bool(dte.comment and "Código de autorización" in str(dte.comment))

            payment_row = (
                self.db.query(DtePaymentDataModel)
                .filter(DtePaymentDataModel.folio == folio)
                .filter(DtePaymentDataModel.payment_status == "completed")
                .order_by(DtePaymentDataModel.id.desc())
                .first()
            )
            if not payment_row:
                continue
            if payment_row.approval_code and already_has_comment:
                continue

            approval_code = payment_row.approval_code
            if not approval_code and payment_row.raw_payload:
                try:
                    gateway = (_json.loads(payment_row.raw_payload) or {}).get("gateway")
                    approval_code = approval_code_from_gateway(gateway)
                except (ValueError, TypeError):
                    approval_code = None
            if not approval_code and payment_row.order_id:
                try:
                    gateway = PaymentGatewayClass().get_order(payment_row.order_id) or {}
                    approval_code = approval_code_from_gateway(gateway)
                except Exception:
                    approval_code = None
            if not approval_code:
                continue

            changed = False
            if payment_row.approval_code != approval_code:
                payment_row.approval_code = approval_code
                changed = True
            comment_value = f"Código de autorización: {approval_code}"
            if dte.comment != comment_value:
                dte.comment = comment_value
                dte.payment_comment = comment_value
                changed = True
            if changed:
                summary["synced"] += 1

        if summary["synced"]:
            try:
                self.db.commit()
            except Exception as exc:
                self.db.rollback()
                print(f"[check_payments_v2] sync commit error: {exc}", flush=True)

        print(
            f"[check_payments_v2] checked={summary['checked']} paid={summary['paid']} "
            f"pending={summary['pending']} skipped={summary['skipped']} synced={summary['synced']}",
            flush=True,
        )
        return summary
