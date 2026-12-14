const form = document.querySelector('#form');
const result = document.querySelector('#result');

form.addEventListener('submit', async event => {
  event.preventDefault();
  const button = document.querySelector('#greet');
  button.disabled = true;
  result.textContent = 'Loading…';
  try {
    const query = new URLSearchParams(new FormData(form));
    const response = await fetch('api/greeting?' + query);
    if (!response.ok) throw new Error('HTTP ' + response.status);
    result.textContent = (await response.json()).message;
  } catch (error) {
    result.textContent = 'Unable to load greeting: ' + error.message;
  } finally {
    button.disabled = false;
  }
});
