from types import SimpleNamespace

from unittest import TestCase as SimpleTestCase

from siteos_whatsapp.template_composer import (
    TemplateCompositionError, compose_template_parameters, template_composer_schema,
)


class WhatsAppTemplateComposerTests(SimpleTestCase):
    def template(self, components):
        return SimpleNamespace(name='follow_up', components_json=components)

    def authentication(self, button_type='URL', otp_type='COPY_CODE'):
        return SimpleNamespace(name='verification', category='authentication', components_json=[
            {'type': 'BODY', 'text': '*{{1}}* is your verification code.'},
            {'type': 'FOOTER', 'text': 'This code expires in 5 minutes.'},
            {'type': 'BUTTONS', 'buttons': [{'type': button_type, 'otp_type': otp_type,
                'text': 'Copy code', 'url': 'https://www.whatsapp.com/otp/code/?otp_type=' + otp_type + '&code=otp{{1}}'}]}])

    def test_authentication_uses_one_ephemeral_input_and_identical_body_and_button_values(self):
        for button_type, otp_type in (('URL', 'COPY_CODE'), ('OTP', 'COPY_CODE'), ('URL', 'ONE_TAP'), ('URL', 'ZERO_TAP')):
            with self.subTest(button_type=button_type, otp_type=otp_type):
                template = self.authentication(button_type, otp_type)
                schema = template_composer_schema(template)
                self.assertFalse(schema['unsupported_reason'])
                self.assertEqual(len(schema['fields']), 1)
                self.assertTrue(schema['fields'][0]['sensitive'])
                self.assertEqual(schema['fields'][0]['max_length'], 15)
                self.assertEqual(compose_template_parameters(template, {'template_authentication_code': '001234'}), [
                    {'type': 'body', 'parameters': [{'type': 'text', 'text': '001234'}]},
                    {'type': 'button', 'sub_type': 'url', 'index': '0',
                        'parameters': [{'type': 'text', 'text': '001234'}]}])

    def test_authentication_rejects_missing_overlong_or_non_alphanumeric_codes(self):
        for value in ('', ' ', 'x' * 16, '12 34', '12\n34', '验证码', '🔑123'):
            with self.subTest(value=value), self.assertRaises(TemplateCompositionError):
                compose_template_parameters(self.authentication(), {'template_authentication_code': value})

    def test_authentication_rejects_generic_url_coupon_or_incomplete_body(self):
        for mutate in ('coupon', 'header', 'two-body-vars', 'missing-text', 'external-url', 'extra-button'):
            template = self.authentication()
            if mutate == 'coupon': template.components_json[-1]['buttons'][0]['type'] = 'COPY_CODE'
            if mutate == 'header': template.components_json.insert(0, {'type': 'HEADER', 'format': 'IMAGE'})
            if mutate == 'two-body-vars': template.components_json[0]['text'] = '{{1}} {{2}}'
            if mutate == 'missing-text': del template.components_json[0]['text']
            if mutate == 'external-url': template.components_json[-1]['buttons'][0]['url'] = 'https://example.test/{{1}}'
            if mutate == 'extra-button': template.components_json[-1]['buttons'].append({'type': 'QUICK_REPLY'})
            with self.subTest(mutate=mutate):
                self.assertTrue(template_composer_schema(template)['unsupported_reason'])

    def test_numeric_variables_follow_component_order_and_repeat_once(self):
        template = self.template([
            {'type': 'HEADER', 'format': 'TEXT', 'text': 'For {{1}}'},
            {'type': 'BODY', 'text': 'Hello {{2}}, quote {{1}} / {{2}}'},
            {'type': 'BUTTONS', 'buttons': [{'type': 'URL', 'text': 'View', 'url': 'https://example.test/{{1}}'}]},
        ])
        schema = template_composer_schema(template)
        self.assertEqual([f['name'] for f in schema['fields']],
                         ['template_header_1', 'template_body_1', 'template_body_2', 'template_button_0_1'])
        parameters = compose_template_parameters(template, {
            'template_header_1': 'Amina', 'template_body_1': 'Q-12',
            'template_body_2': 'Amina', 'template_button_0_1': 'quote-12',
        })
        self.assertEqual(parameters[1], {'type': 'body', 'parameters': [
            {'type': 'text', 'text': 'Q-12'}, {'type': 'text', 'text': 'Amina'}]})
        self.assertEqual(parameters[2], {'type': 'button', 'sub_type': 'url', 'index': '0',
            'parameters': [{'type': 'text', 'text': 'quote-12'}]})

    def test_named_variables_keep_provider_parameter_names(self):
        template = self.template([{'type': 'BODY', 'text': '{{customer_name}} / {{reference}}'}])
        self.assertEqual(compose_template_parameters(template, {
            'template_body_customer_name': '客户', 'template_body_reference': 'X-1',
        }), [{'type': 'body', 'parameters': [
            {'type': 'text', 'parameter_name': 'customer_name', 'text': '客户'},
            {'type': 'text', 'parameter_name': 'reference', 'text': 'X-1'}]}])

    def test_missing_and_blank_values_are_rejected_before_queue(self):
        template = self.template([{'type': 'BODY', 'text': 'Hi {{1}}'}])
        for values in ({}, {'template_body_1': '  '}, {'template_body_1': 'x' * 1025}):
            with self.subTest(values=bool(values)), self.assertRaises(TemplateCompositionError):
                compose_template_parameters(template, values)

    def test_unsupported_components_are_explicit_not_silently_dropped(self):
        for component in (
            {'type': 'HEADER', 'format': 'LOCATION'},
            {'type': 'BODY', 'text': '{{1}} {{3}}'},
            {'type': 'BODY', 'text': '{{1}} {{name}}'},
            {'type': 'BODY', 'text': '{{invalid name}}'},
            {'type': 'CAROUSEL', 'cards': []},
        ):
            with self.subTest(component=component):
                template = self.template([component])
                self.assertTrue(template_composer_schema(template)['unsupported_reason'])
                with self.assertRaises(TemplateCompositionError):
                    compose_template_parameters(template, {})

    def test_static_body_and_buttons_need_no_parameters(self):
        template = self.template([{'type': 'BODY', 'text': 'Thank you'},
            {'type': 'BUTTONS', 'buttons': [{'type': 'PHONE_NUMBER', 'text': 'Call', 'phone_number': '+15550000000'}]}])
        self.assertEqual(compose_template_parameters(template, {}), [])

    def test_corrupted_component_storage_is_not_accepted_as_static(self):
        for components in ({'text': 'wrong'}, [None], [{'type': 'BODY', 'text': ['wrong']}]):
            with self.subTest(components=components):
                self.assertTrue(template_composer_schema(self.template(components))['unsupported_reason'])

    def test_media_headers_describe_required_local_file_without_inventing_a_provider_id(self):
        for kind in ('IMAGE', 'VIDEO', 'DOCUMENT'):
            with self.subTest(kind=kind):
                template = self.template([{'type': 'HEADER', 'format': kind},
                                          {'type': 'BODY', 'text': 'Hello {{1}}'}])
                schema = template_composer_schema(template)
                self.assertFalse(schema['unsupported_reason'])
                self.assertEqual(schema['media_header']['type'], kind.lower())
                self.assertTrue(schema['media_header']['accept'])
                self.assertEqual(compose_template_parameters(template, {'template_body_1': 'Customer'}),
                    [{'type': 'body', 'parameters': [{'type': 'text', 'text': 'Customer'}]}])

    def test_copy_code_button_has_its_own_typed_coupon_parameter(self):
        template = self.template([{'type': 'BODY', 'text': 'Offer {{1}}'},
            {'type': 'BUTTONS', 'buttons': [{'type': 'COPY_CODE', 'example': 'SAMPLE'}]}])
        schema = template_composer_schema(template)
        self.assertFalse(schema['unsupported_reason'])
        self.assertEqual(schema['fields'][-1]['max_length'], 15)
        params = compose_template_parameters(template, {'template_body_1': 'Q-1', 'template_button_0_code': 'Q-1'})
        self.assertEqual(params[-1], {'type': 'button', 'sub_type': 'copy_code', 'index': '0',
            'parameters': [{'type': 'coupon_code', 'coupon_code': 'Q-1'}]})
        for code in ('', 'x' * 16):
            with self.assertRaises(TemplateCompositionError):
                compose_template_parameters(template, {'template_body_1': 'Q-1', 'template_button_0_code': code})
