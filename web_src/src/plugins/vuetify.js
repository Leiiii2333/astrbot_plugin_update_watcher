import { createVuetify } from 'vuetify';
import * as components from 'vuetify/components';
import * as directives from 'vuetify/directives';
import '@mdi/font/css/materialdesignicons.css';
import 'vuetify/styles';

const astrbotLight = {
  dark: false,
  colors: { primary: '#3c96ca', secondary: '#2f86bd', info: '#03c9d7', success: '#00c853', warning: '#ffc107', error: '#f44336', background: '#ffffff', surface: '#ffffff' },
};
const astrbotDark = {
  dark: true,
  colors: { primary: '#5ba4d4', secondary: '#4a95c4', info: '#03c9d7', success: '#52c41a', warning: '#faad14', error: '#ff4d4f', background: '#1a1a1a', surface: '#242424' },
};
export default createVuetify({
  components,
  directives,
  theme: { defaultTheme: 'astrbotLight', themes: { astrbotLight, astrbotDark } },
  defaults: {
    VCard: { rounded: 'lg', elevation: 0, border: true },
    VTextField: { variant: 'outlined', density: 'comfortable', hideDetails: 'auto' },
    VSelect: { variant: 'outlined', density: 'comfortable', hideDetails: 'auto' },
    VTextarea: { variant: 'outlined', density: 'comfortable', hideDetails: 'auto' },
    VSnackbar: { elevation: 6, rounded: 'lg', timeout: 3600 },
  },
});
