"""Apply explicitly requested account permissions after a confirmed registration."""


class RegistrationPermissions:
    def __init__(self, processor):
        self.processor = processor

    def apply(self, registration_id, identity_kind, identity_id, requested):
        results = {key: {"state":"not_requested"} for key in ("ui","access1")}
        if not isinstance(requested, dict):
            return {key: {"state":"failed","reason":"invalid_request"} for key in results}
        if not isinstance(registration_id,str) or not registration_id or identity_kind not in ("person","guest") or not identity_id:
            return {key: {"state":"failed","reason":"invalid_registration"} if requested.get(key) else result
                    for key,result in results.items()}
        ui = requested.get("ui")
        if ui:
            access = getattr(self.processor,"access_control",None)
            keys = {"user_id","role","valid_from","valid_until"} if identity_kind == "guest" else {"user_id","role"}
            if not isinstance(ui,dict) or set(ui) != keys or ui["role"] is None:
                results["ui"] = {"state":"failed","reason":"invalid_role_request"}
            elif access is None:
                results["ui"] = {"state":"pending","reason":"role_service_unavailable"}
            else:
                try:
                    if access.policy()["enabled"]:
                        results["ui"] = access.assign(ui["user_id"],ui["role"],registration=registration_id,
                                                       binding=[identity_kind,identity_id],
                                                       window=[ui["valid_from"],ui["valid_until"]] if identity_kind == "guest" else None)
                    else:
                        results["ui"] = {"state":"pending","reason":"policy_disabled"}
                except ValueError as error:
                    results["ui"] = {"state":"failed","reason":str(error)}
                except OSError:
                    results["ui"] = {"state":"pending","reason":"role_service_unavailable"}
        if requested.get("access1"):
            authority = getattr(self.processor,"registration_access1",None)
            if authority is None:
                results["access1"] = {"state":"pending","reason":"external_authority_required"}
            else:
                try:
                    results["access1"] = authority.apply(registration_id,identity_kind,identity_id,requested["access1"])
                except Exception:
                    results["access1"] = {"state":"pending","reason":"authority_unavailable"}
        return results
