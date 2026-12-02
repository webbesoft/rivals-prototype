from django.core.mail import EmailMessage, EmailMultiAlternatives


def html_body(message: EmailMessage) -> str:
    assert isinstance(message, EmailMultiAlternatives)
    assert len(message.alternatives) == 1
    content, mimetype = message.alternatives[0]
    assert mimetype == "text/html"
    assert isinstance(content, str)
    return content
