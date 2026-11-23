"""Business logic, kept separate from the HTTP layer in app.api.

whatsapp_webhook checks and routes webhook deliveries, message_store stores them, and
whatsapp_signature makes and checks Meta's webhook signatures.
"""
